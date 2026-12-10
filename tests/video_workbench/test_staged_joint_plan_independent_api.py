"""Separate creative jobs share frozen inputs and use explicit step decisions."""
from copy import deepcopy

from fastapi.testclient import TestClient

from agent_service.contracts import digest
from agent_service.profiles.video_joint_plan_staged_contract import creative_stage_input_sha256
from test_joint_plan_api import Gateway, start
from test_staged_joint_plan_api import StagedGateway, creative_result
from video_workbench.app import create_app


class IndependentGateway(StagedGateway):
    def collect(self, job_id, input_sha256, step_input):
        assert input_sha256 == digest(step_input)
        creative_input = step_input['creative_input']
        step = step_input['step']
        prior = {row['step']: row['result'] for row in step_input['prior']}
        rows = creative_result(creative_input)['stages']
        output = deepcopy(next(row['result'] for row in rows if row['step'] == step))
        if feedback := step_input.get('feedback'):
            assert feedback['segment_id'] == 'task'
            assert feedback['previous_result'] == output
            output['segments'][0]['title'] = 'Waiting in the queue'
        return dict(schema_version='video-joint-plan-creative-step-result.v1', input_sha256=input_sha256, step=step,
            stage=dict(step=step, input_sha256=creative_stage_input_sha256(creative_input, step, prior),
                       output_sha256=digest(output), result=output))


def test_independent_steps_wait_revise_and_resume_using_bound_outputs(tmp_path):
    legacy = Gateway()
    combined = StagedGateway('creative')
    independent = IndependentGateway('creative')
    technical = StagedGateway('technical')
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False,
        joint_plan_enabled=True, joint_plan_gateway=legacy, staged_joint_plan_enabled=True,
        staged_creative_gateway=combined, staged_technical_gateway=technical,
        staged_independent_enabled=True, staged_independent_gateway=independent, trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='Task queue', script='A worker accepts a task.')).json()
        started = start(client, project)
        assert started.status_code == 202, started.text
        operation_id = started.json()['id']
        path = f'/api/v1/joint-plan-operations/{operation_id}/creative-step'
        workflow = app.state.joint_plan_workflow

        def operation():
            return workflow.store.public_operation('local-developer', operation_id)['staged']

        independent.lose_response = True
        workflow.tick()
        assert operation()['creative_steps'][0]['step'] == 'script'
        independent.lose_response = False
        workflow.tick()
        assert independent.submits == 1
        first = operation()
        assert first['mode'] == 'independent' and first['awaiting_step'] == 'script'
        row, = first['creative_steps']
        assert row['status'] == 'validated'
        workflow.tick()
        assert independent.submits == 1 and technical.submits == 0

        revise = dict(action='revise', expected_output_sha256=row['output_sha256'],
                      notes=['Name the wait explicitly.'], segment_id='task')
        refused = client.post(path + '/script', json=dict(revise, expected_output_sha256='0' * 64))
        assert refused.status_code == 409
        revised = client.post(path + '/script', json=revise)
        assert revised.status_code == 200, revised.text
        assert client.post(path + '/script', json=revise).json() == revised.json()
        workflow.tick()
        script, = operation()['creative_steps']
        assert script['result']['segments'][0]['title'] == 'Waiting in the queue'
        assert script['output_sha256'] != row['output_sha256']
        assert independent.submits == 2

        for step in ('script', 'narration', 'storyboard'):
            state = operation()
            assert state['awaiting_step'] == step
            stage = state['creative_steps'][-1]
            assert stage['step'] == step and stage['status'] == 'validated'
            body = dict(action='confirm', expected_output_sha256=stage['output_sha256'])
            confirmed = client.post(f'{path}/{step}', json=body)
            assert confirmed.status_code == 200, confirmed.text
            assert client.post(f'{path}/{step}', json=body).status_code == 200
            workflow.tick()

        state = operation()
        assert state['phase'] == 'technical' and 'awaiting_step' not in state
        assert [row['status'] for row in state['creative_steps']] == ['confirmed'] * 3
        assert legacy.submits == combined.submits == 0
        assert independent.submits == 4 and technical.submits == 1
        jobs = list(independent.inputs.values())
        assert [document['step'] for document in jobs] == ['script', 'script', 'narration', 'storyboard']
        assert len({digest(document['creative_input']) for document in jobs}) == 1
        assert jobs[2]['prior'][0]['output_sha256'] == script['output_sha256']
        assert jobs[3]['prior'][0] == jobs[2]['prior'][0]
        result = client.get(f'/api/v1/projects/{project["id"]}/joint-plan').json()
        version, = result['versions']
        assert version['result']['scenes'][0]['title'] == 'Waiting in the queue'
