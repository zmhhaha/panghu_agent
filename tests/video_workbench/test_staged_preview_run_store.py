from copy import deepcopy

import pytest

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_joint_plan_staged_contract import (
    MULTI_SHOT_INSTRUCTION_REVISION, make_creative_input, make_technical_input, validate_technical_result,
)
from video_workbench.joint_plan_store import JointPlanStore
from video_workbench.production_run_store import ProductionRunStore, packed
from video_workbench.store import Store

from test_joint_plan_gateway import document as planning_fixture
from test_staged_joint_plan_api import StagedGateway, creative_result


@pytest.fixture
def staged_preview_candidate(tmp_path):
    store = Store(tmp_path / 'preview.db')
    joint = JointPlanStore(store)
    production = ProductionRunStore(store, joint, None, None)
    planning = dict(planning_fixture(), schema_version='video-joint-plan-input.v2')
    planning['project']['script'] = 'A task enters the queue. A worker accepts it.'
    binding = dict(project_id='project', instruction_revision=MULTI_SHOT_INSTRUCTION_REVISION)
    creative_input = make_creative_input(planning, binding)
    creative = creative_result(creative_input, split=True)
    technical_input = make_technical_input(creative_input, creative)
    technical_result = StagedGateway('technical', recording='independent').collect(
        'technical-job', digest(technical_input), technical_input)
    checked = validate_technical_result(technical_result, technical_input)
    mapping = checked['scene_adaptation']
    assert 'storyboard_shots' not in mapping
    staged = dict(binding=binding, creative_result=creative, creative_input_sha256=digest(creative_input),
                  creative_result_sha256=digest(creative))
    operation = dict(document=planning, staged=staged)
    version = dict(id='candidate', operation_id='operation', staged=joint._public_staged(staged),
                   staged_adaptation=dict(mapping=mapping))
    with store.transaction() as db:
        db.execute('INSERT INTO joint_plan_operations VALUES (?,?,?,?,?,?)',
            ('operation', 'owner', 'project', 'operation-key', 'input', packed(operation)))
        db.execute('INSERT INTO joint_plan_versions VALUES (?,?,?,?,?)',
            ('candidate', 'owner', 'project', 'operation', packed(version)))
    adopted = dict(deepcopy(mapping), scenes=[dict(row, project_scene_id=f'scene-{index}')
        for index, row in enumerate(mapping['scenes'], 1)])
    route = dict(scenes=[dict(scene_id=scene['project_scene_id']) for scene in adopted['scenes']])
    run = dict(owner='owner', project_id='project', joint_plan_version_id='candidate', status='queued',
               frozen=dict(joint_plan=dict(scene_adaptation=adopted)), rendering_route=route)
    return production, run, operation


def test_old_staged_candidate_recovers_complete_storyboard_for_preview(staged_preview_candidate):
    production, run, _ = staged_preview_candidate
    with production.store.transaction() as db:
        production._freeze_staged_preview_review(db, run)

    staged = run['staged_review']
    assert staged['candidate_version_id'] == 'candidate'
    assert [rows[0]['visual_relation'] for rows in staged['beats'].values()] == [
        'The card cannot enter until the worker becomes free.',
        'The card cannot enter until the worker becomes free.',
    ]
    assert production.public(run)['staged_preview_review'] == dict(candidate_version_id='candidate', outstanding=[
        dict(scene_id='scene-1', beat_id='cue-1', shot_id='shot-1'),
        dict(scene_id='scene-2', beat_id='cue-2', shot_id='shot-2'),
    ])


@pytest.mark.parametrize('changed', ['creative_result', 'adopted_mapping'])
def test_staged_preview_rejects_changed_creative_binding(staged_preview_candidate, changed):
    production, run, operation = staged_preview_candidate
    with production.store.transaction() as db:
        if changed == 'creative_result':
            operation['staged']['creative_result']['stages'][-1]['result']['shots'][0]['visual_relation'] = 'Changed'
            db.execute('UPDATE joint_plan_operations SET document=? WHERE id=?', (packed(operation), 'operation'))
        else:
            run['frozen']['joint_plan']['scene_adaptation']['scenes'][0]['shot_ids'] = ['shot-2']
        with pytest.raises(ServiceError, match='staged_preview_binding_invalid'):
            production._freeze_staged_preview_review(db, run)
    assert 'staged_review' not in run
