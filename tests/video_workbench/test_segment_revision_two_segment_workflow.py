"""Recorded multi-segment revisions must not let a model rewrite another segment."""
from copy import deepcopy

import pytest

from agent_service.contracts import digest
from agent_service.profiles.video_joint_plan_staged import creative_step_task
from agent_service.profiles.video_joint_plan_staged_contract import make_creative_step_result
from agent_service.profiles.video_joint_plan_staged_scenes import visual_setting_sha256
from test_joint_plan_api import start
from test_staged_joint_plan_api import creative_result, direct_track
import test_recording_first_api as recording_fixture


class TwoSegmentGateway(recording_fixture.RecordingGateway):
    drift = False

    def collect(self, job_id, input_sha256, request):
        task = creative_step_task(request, input_sha256)
        source, step = request['creative_input'], request['step']
        fixture = dict(schema_version=source['schema_version'], planning_input=source['planning_input'],
                       binding=dict(instruction_revision=task['instruction_revision']))
        output = next(row['result'] for row in creative_result(fixture)['stages'] if row['step'] == step)
        if step == 'script':
            output['segments'].append(dict(deepcopy(output['segments'][0]), segment_id='end', title='Finish'))
        elif step == 'narration':
            output['segments'][0]['recording_hint'] = dict(multi_shot_expected=False, unit_plan='single',
                                                            reason='', break_offsets=[])
            output['segments'].append(dict(deepcopy(output['segments'][0]), segment_id='end'))
        elif request.get('feedback', {}).get('restructure_segment'):
            output = deepcopy(request['feedback']['previous_result'])
            output['shots'][0]['visual_description'] += ' The card pauses.'
            if self.drift:
                output['shots'][1]['visual_description'] += ' Unapproved outside edit.'
        else:
            output['visual_setting_sha256'] = visual_setting_sha256(source['planning_input'], request['prior'][0]['result'])
            first = output['shots'][0]
            second = dict(deepcopy(first), shot_id='shot-2', segment_id='end')
            output['shots'].append(second)
            output['direction'] = direct_track(output['shots'])
            for shot, clock in zip(output['shots'], source['recording_timeline']['segments']):
                shot['end_seconds'] = clock['duration_seconds']
                word = clock['anchors'][1]
                text = next(row['narration'] for row in request['prior'][1]['result']['segments']
                            if row['segment_id'] == shot['segment_id'])
                shot['cue'].update(id='cue-' + shot['shot_id'], start=word['start'], end=word['end'],
                    excerpt=text[word['start']:word['end']], at_seconds=word['start_seconds'])
        return make_creative_step_result(request, output)


@pytest.mark.parametrize('drift', [False, True])
def test_two_segment_restructure_freezes_unselected_segment(tmp_path, monkeypatch, drift):
    monkeypatch.setattr(recording_fixture, 'RecordingGateway', TwoSegmentGateway)
    with recording_fixture.recording_run(tmp_path, recording_first=True) as run:
        run.independent.drift = drift
        assert run.action('start').status_code == 200
        for _ in range(4):
            run.workflow.tick()
        assert run.recording()['status'] == 'awaiting_confirmation'
        assert run.action('confirm_timeline').status_code == 200
        run.workflow.tick()
        run.confirm('storyboard')
        run.workflow.tick()
        parent = run.store.operation(run.operation_id)
        assert parent['status'] == 'completed', parent['error']
        old_board = parent['staged']['creative_result']['stages'][2]['result']
        project = run.client.get(f'/api/projects/{run.project["id"]}').json()
        response = start(run.client, project, key='two-segment-restructure',
            refinement=dict(version_id=parent['version_id'], notes=['Change only the first segment.']),
            staged_revision=dict(restart_step='storyboard', segment_id='task', restructure_segment=True))
        assert response.status_code == 202, response.text
        child_id = response.json()['id']
        run.workflow.tick()
        child = run.store.operation(child_id)
        if drift:
            assert child['status'] == 'failed'
            assert child['error'] == 'joint_plan_refinement_outside_target'
            assert child['version_id'] is None
        else:
            state = run.store.public_operation('local-developer', child_id)['staged']
            board = state['creative_steps'][-1]['result']
            assert board['shots'][1] == old_board['shots'][1]
            assert board['direction']['shots'][1] == old_board['direction']['shots'][1]
            response = run.client.post(f'/api/v1/joint-plan-operations/{child_id}/creative-step/storyboard',
                json=dict(action='confirm', expected_output_sha256=state['creative_steps'][-1]['output_sha256']))
            assert response.status_code == 200, response.text
            run.workflow.tick()
            child = run.store.operation(child_id)
            assert child['status'] == 'completed', child['error']
            technical = list(run.technical.inputs.values())[-1]
            source = technical['technical_revision_source']
            assert source['mode'] == 'segment-restructure.v1'
            assert [row['shot_id'] for row in source['shot_selections']] == ['shot-2']
            assert technical['creative_result']['stages'][2]['result']['shots'][1] == old_board['shots'][1]
        assert run.store.operation(run.operation_id) == parent
