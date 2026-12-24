"""Revalidate creative output before reusing it in a staged refinement."""
from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_joint_plan_staged_contract import (
    CREATIVE_STAGES, MULTI_SHOT_INSTRUCTION_REVISIONS, SCRIPT_FIELDS,
    make_creative_input, make_creative_result, make_creative_step_input,
    validate_creative_input, validate_creative_result,
)

from .agent import _sha, _uuid


REUSE_SCHEMA = 'video.joint-plan-stage-reuse.v1'
_CATALOG_OPERATION_FIELDS = {'consumer_id', 'task_sha256', 'sha256'}


def _require(condition, code='joint_plan_creative_reuse_source_invalid'):
    if not condition:
        raise ServiceError(code, 409)


def _compatibility(creative_input):
    planning = {key: value for key, value in creative_input['planning_input'].items()
                if key not in {'refinement', 'skill_catalog'}}
    catalog = creative_input['planning_input'].get('skill_catalog')
    if catalog is not None:
        # Each task has its own catalog custody. Compare the frozen contents and policy.
        planning['skill_catalog'] = {key: value for key, value in catalog.items()
                                     if key not in _CATALOG_OPERATION_FIELDS}
    binding = {key: value for key, value in creative_input['binding'].items()
               if key not in {'project_revision', 'staged_revision', 'segment_revision'}}
    if binding.get('library_binding') is not None:
        library = binding['library_binding']
        _require(type(library) is dict, 'joint_plan_creative_reuse_dependencies_changed')
        binding['library_binding'] = {key: value for key, value in library.items() if key != 'batch_id'}
    return digest(dict(planning_input=planning, binding=binding))


def _source_job(staged, row):
    independent = staged.get('independent')
    if independent is None:
        job_id = staged.get('creative_job_id')
        _require(_uuid(job_id))
        return job_id, None
    _require(type(independent) is dict and type(independent.get('steps')) is dict)
    record = independent['steps'].get(row['step'])
    _require(type(record) is dict and record.get('status') == 'confirmed'
             and type(record.get('stage')) is dict)
    summary = {key: value for key, value in row.items() if key != 'result'}
    _require(record['stage'] in (row, summary))
    job_id = record.get('job_id')
    if _uuid(job_id):
        _require('reuse' not in record)
        return job_id, None
    reuse = record.get('reuse')
    _require(job_id is None and type(reuse) is dict)
    checksum = reuse.get('sha256')
    _require(reuse.get('schema') == REUSE_SCHEMA and _sha(checksum)
             and checksum == digest({key: value for key, value in reuse.items() if key != 'sha256'})
             and reuse.get('step') == row['step'] and reuse.get('output_sha256') == row['output_sha256']
             and reuse.get('child_stage_input_sha256') == row['input_sha256'])
    return None, checksum


def rebuild_creative_prefix(parent_operation, parent_version, child_input, *, restart_step):
    """Return ordered confirmed child records for the stages before restart_step."""
    steps = (*CREATIVE_STAGES, 'technical')
    _require(restart_step in steps, 'joint_plan_creative_reuse_step_invalid')
    reusable = steps[:steps.index(restart_step)]
    parent_id, version_id = parent_operation.get('id'), parent_version.get('id')
    project_id = parent_operation.get('project_id')
    staged = parent_operation.get('staged')
    _require(_uuid(parent_id) and _uuid(version_id) and _uuid(project_id)
             and parent_operation.get('version_id') == version_id
             and parent_version.get('operation_id') == parent_id
             and parent_version.get('project_id') == project_id
             and type(staged) is dict and staged.get('phase') == 'technical'
             and type(staged.get('binding')) is dict and type(staged.get('creative_result')) is dict
             and type(parent_operation.get('document')) is dict)
    parent_planning = parent_operation['document']
    parent_result = parent_version.get('result')
    parent_planning_sha256 = digest(parent_planning)
    _require(type(parent_result) is dict and parent_result.get('schema_version') == 'video-joint-plan-result.v2'
             and parent_result.get('input_sha256') == parent_planning_sha256
             and parent_operation.get('input_sha256') == parent_planning_sha256
             and parent_version.get('input_sha256') == parent_planning_sha256)
    parent_input = make_creative_input(parent_planning, staged['binding'],
        recording_timeline=staged.get('recording_timeline'))
    child_input = validate_creative_input(child_input)
    parent_binding, child_binding = parent_input['binding'], child_input['binding']
    _require(parent_binding.get('project_id') == project_id
             and child_binding.get('project_id') == project_id
             and _sha(parent_binding.get('project_input_sha256'))
             and parent_binding.get('instruction_revision') in MULTI_SHOT_INSTRUCTION_REVISIONS
             and type(parent_binding.get('agent_routes')) is dict
             and set(parent_binding['agent_routes']) == {'creative', 'technical'}
             and all(type(route) is dict and bool(route) for route in parent_binding['agent_routes'].values())
             and type(parent_binding.get('prompt_sha256s')) is dict
             and set(parent_binding['prompt_sha256s']) == set(steps)
             and all(_sha(checksum) for checksum in parent_binding['prompt_sha256s'].values()))
    version_staged = parent_version.get('staged')
    _require(type(version_staged) is dict and staged.get('creative_input_sha256') == digest(parent_input)
             and version_staged.get('creative_input_sha256') == staged['creative_input_sha256']
             and version_staged.get('creative_result_sha256') == staged.get('creative_result_sha256'))
    result = validate_creative_result(staged['creative_result'], parent_input)
    result_sha256 = digest(result)
    _require(result_sha256 == staged.get('creative_result_sha256'))
    refinement = child_input['planning_input'].get('refinement', {})
    plan_fields = (*SCRIPT_FIELDS, 'scenes')
    _require(refinement.get('version_id') == version_id
             and all(key in parent_result for key in plan_fields)
             and refinement.get('previous_plan') == {key: parent_result[key] for key in plan_fields},
             'joint_plan_creative_reuse_parent_changed')
    dependency_sha256 = _compatibility(parent_input)
    _require(dependency_sha256 == _compatibility(child_input), 'joint_plan_creative_reuse_dependencies_changed')

    source_rows = result['stages'][:len(reusable)]
    outputs = {row['step']: row['result'] for row in source_rows}
    rebound = (make_creative_result(child_input, outputs)['stages'] if restart_step == 'technical'
               else make_creative_step_input(child_input, restart_step, outputs)['prior'])
    records = {}
    for source, child in zip(source_rows, rebound, strict=True):
        step = child['step']
        _require(child['output_sha256'] == source['output_sha256'])
        job_id, source_reuse_sha256 = _source_job(staged, source)
        receipt = dict(schema=REUSE_SCHEMA, step=step, parent_operation_id=parent_id, parent_version_id=version_id,
            parent_job_id=job_id, parent_reuse_sha256=source_reuse_sha256, parent_creative_result_sha256=result_sha256,
            parent_stage_input_sha256=source['input_sha256'], child_stage_input_sha256=child['input_sha256'],
            output_sha256=child['output_sha256'], dependency_sha256=dependency_sha256)
        receipt['sha256'] = digest(receipt)
        records[step] = dict(status='confirmed', job_id=None, stage=child, reuse=receipt)
    return records
