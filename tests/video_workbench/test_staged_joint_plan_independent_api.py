"""Separate creative jobs share frozen inputs and use explicit step decisions."""
from copy import deepcopy
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import digest
from agent_service.profiles.video_joint_plan_staged_contract import creative_stage_input_sha256, validate_technical_result
from agent_service.profiles.video_joint_plan_staged_scenes import visual_setting_sha256
from agent_service.skill_tool_evidence import SkillToolObserver
from test_animation_wikiskill_production import adapter, release
from test_joint_plan_api import Gateway, start
from test_staged_joint_plan_api import StagedGateway, creative_result
from video_workbench.app import create_app
from video_workbench.joint_plan_store import JointPlanStore


@pytest.mark.parametrize('status,job_id', [
    ('queued', None), ('submitting', None), ('queued', 'agent-id'), ('running', 'agent-id'),
    ('timed_out', None), ('timed_out', 'agent-id'), ('cancelled', None), ('failed', 'agent-id'),
])
def test_unfinished_creative_step_preserves_dispatch_state(status, job_id):
    staged = dict(phase='creative', independent=dict(current_step='script', steps={}))
    op = dict(status=status, job_id=job_id, staged=staged)
    row, = JointPlanStore._public(op)['staged']['creative_steps']
    assert row == dict(step='script', status=status, job_id=job_id)


class IndependentGateway(StagedGateway):
    def collect(self, job_id, input_sha256, step_input):
        assert input_sha256 == digest(step_input)
        creative_input = step_input['creative_input']
        step = step_input['step']
        prior = {row['step']: row['result'] for row in step_input['prior']}
        rows = creative_result(creative_input, split=self.recording != 'single')['stages']
        output = deepcopy(next(row['result'] for row in rows if row['step'] == step))
        if feedback := step_input.get('feedback'):
            assert feedback['previous_result'] == output
            if step == 'script':
                assert feedback['segment_id'] == 'task'
                output['segments'][0]['title'] = 'Waiting in the queue'
            else:
                assert step == 'storyboard' and feedback['shot_id'] == 'shot-1'
                output['shots'][0]['visual_description'] += ' Keep the card near the left edge.'
        return dict(schema_version='video-joint-plan-creative-step-result.v1', input_sha256=input_sha256, step=step,
            stage=dict(step=step, input_sha256=creative_stage_input_sha256(creative_input, step, prior),
                       output_sha256=digest(output), result=output))


class CatalogTechnicalGateway(StagedGateway):
    def __init__(self, skill_adapter):
        super().__init__('technical')
        self.skill_adapter = skill_adapter

    def collect(self, job_id, input_sha256, document):
        raw = super().collect(job_id, input_sha256, document)
        catalog = document['creative_input']['planning_input']['skill_catalog']
        delivery = self.skill_adapter.get_bundle(catalog['recipient_owner'], catalog['consumer_id'], catalog['sha256'])
        evidence = SkillToolObserver(catalog, delivery['packages'], input_sha256=input_sha256).finish(str(uuid4()))
        raw['skill_tool_evidence_sha256'] = evidence['sha256']
        result = validate_technical_result(raw, document, tool_evidence_sha256=evidence['sha256'],
                                           read_package_sha256s=set())
        return dict(result, evidence=evidence, skill_delivery=delivery)


class OutOfScopeTechnicalGateway(StagedGateway):
    def collect(self, job_id, input_sha256, document):
        raw = super().collect(job_id, input_sha256, document)
        if 'technical_revision_source' in document:
            raw['shot_selections'][1]['implementation'] = 'Redraw a shot outside the selected scope.'
        return raw


class NarrationRevisionGateway(StagedGateway):
    def __init__(self, *, drift=False):
        super().__init__('creative')
        self.drift = drift

    def collect(self, job_id, input_sha256, step_input):
        creative = step_input['creative_input']
        step = step_input['step']
        prior = {row['step']: row['result'] for row in step_input['prior']}
        baseline = {row['step']: row['result'] for row in creative_result(creative)['stages']}
        script, narration, storyboard = (baseline[key] for key in ('script', 'narration', 'storyboard'))
        script['segments'].append(dict(script['segments'][0], segment_id='end', title='Wrap up'))
        before = narration['segments'][0]
        narration['segments'].append(dict(before, segment_id='end'))
        shot = storyboard['shots'][0]
        storyboard['shots'].append(dict(shot, segment_id='end', shot_id='shot-2', cue=dict(shot['cue'], id='cue-2')))
        storyboard['visual_setting_sha256'] = visual_setting_sha256(creative['planning_input'], script)
        if step_input.get('feedback') and step == 'narration':
            assert step_input['feedback']['segment_id'] == 'end'
            narration['segments'][1]['narration'] += ' The task is done.'
        if step_input.get('feedback') and step == 'storyboard':
            feedback = step_input['feedback']
            assert feedback['previous_narration'] == narration and feedback['previous_result'] == storyboard
            revised_text = prior['narration']['segments'][1]['narration']
            final_shot = storyboard['shots'][1]
            final_shot['narration_end'] = len(revised_text)
            final_shot['cue'].update(start=len(before['narration']) + 1, end=len(revised_text),
                                    excerpt='The task is done.')
            if self.drift:
                storyboard['shots'][0]['visual_steps'] = ['Draw an unrelated second task card.']
        output = baseline[step]
        return dict(schema_version='video-joint-plan-creative-step-result.v1', input_sha256=input_sha256, step=step,
            stage=dict(step=step, input_sha256=creative_stage_input_sha256(creative, step, prior),
                       output_sha256=digest(output), result=output))


class NarrationRevisionTechnicalGateway(StagedGateway):
    def __init__(self, *, drift=False):
        super().__init__('technical')
        self.drift = drift

    def collect(self, job_id, input_sha256, document):
        raw = super().collect(job_id, input_sha256, document)
        if 'technical_revision_source' in document:
            source = document['technical_revision_source']
            assert source['affected_segment_ids'] == ['end']
            assert source['shot_selections'] == raw['shot_selections'][:1]
            assert source['scene_groups'] == raw['scene_groups'][:1]
            if self.drift:
                raw['shot_selections'][0]['implementation'] = 'Redraw the untouched queue.'
        return raw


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

        assert operation()['creative_steps'] == [dict(step='script', status='queued', job_id=None)]
        independent.lose_response = True
        workflow.tick()
        assert operation()['creative_steps'] == [dict(step='script', status='submitting', job_id=None)]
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


@pytest.mark.parametrize('drift', [None, 'storyboard', 'technical'])
def test_narration_revision_keeps_unaffected_storyboard_and_technical_rows(tmp_path, drift):
    independent = NarrationRevisionGateway(drift=drift == 'storyboard')
    technical = NarrationRevisionTechnicalGateway(drift=drift == 'technical')
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False,
        joint_plan_enabled=True, joint_plan_gateway=Gateway(), staged_joint_plan_enabled=True,
        staged_creative_gateway=StagedGateway('creative'), staged_technical_gateway=technical,
        staged_independent_enabled=True, staged_independent_gateway=independent, trusted_hosts={'testserver'})
    workflow = app.state.joint_plan_workflow
    store = workflow.store
    owner = 'local-developer'
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='Task queue', script='A worker accepts a task.')).json()
        original = start(client, project)
        assert original.status_code == 202, original.text
        source_id = original.json()['id']

        def confirm(operation_id, step):
            state = store.public_operation(owner, operation_id)['staged']
            assert state['awaiting_step'] == step
            reply = client.post(f'/api/v1/joint-plan-operations/{operation_id}/creative-step/{step}',
                json=dict(action='confirm', expected_output_sha256=state['creative_steps'][-1]['output_sha256']))
            assert reply.status_code == 200, reply.text

        workflow.tick()
        for step in ('script', 'narration', 'storyboard'):
            confirm(source_id, step)
            workflow.tick()
        source = store.operation(source_id)
        assert source['status'] == 'completed'
        project = client.get(f'/api/projects/{project["id"]}').json()
        response = start(client, project, key='narration-revision',
            refinement=dict(version_id=source['version_id'], notes=['Explain the end more clearly.']),
            staged_revision=dict(restart_step='narration', segment_id='end'))
        assert response.status_code == 202, response.text
        child_id = response.json()['id']
        workflow.tick()
        confirm(child_id, 'narration')
        workflow.tick()
        if drift != 'storyboard':
            confirm(child_id, 'storyboard')
            workflow.tick()
        child = store.operation(child_id)
        if drift:
            assert child['status'] == 'failed' and child['error'] == 'joint_plan_refinement_outside_target'
            assert child['version_id'] is None
        else:
            assert child['status'] == 'completed'
            original = store.version(owner, source['version_id'])
            revised = store.version(owner, child['version_id'])
            assert revised['result']['scenes'][0] == original['result']['scenes'][0]
            assert revised['result']['scenes'][1]['narration'].endswith('The task is done.')
            assert revised['result']['scenes'][1]['segment_id'] == original['result']['scenes'][1]['segment_id']
        assert store.operation(source_id) == source


@pytest.mark.parametrize('restart_step', ['storyboard', 'technical', 'route_drift', 'adopted', 'outside_target'])
def test_scoped_revision_reuses_validated_parent_artifacts(tmp_path, restart_step):
    legacy, combined = Gateway(), StagedGateway('creative')
    independent, technical = IndependentGateway('creative'), StagedGateway('technical')
    catalog_calls, catalog_state, library = None, None, None
    if restart_step == 'adopted':
        original = release(count=1)
        catalog_calls, catalog_state = [], dict(active=original, recent={original['id']: original})
        library = adapter(tmp_path, catalog_state, catalog_calls)
        technical = CatalogTechnicalGateway(library)
    elif restart_step == 'outside_target':
        independent = IndependentGateway('creative', recording='independent')
        technical = OutOfScopeTechnicalGateway('technical', recording='independent')
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False,
        joint_plan_enabled=True, joint_plan_gateway=legacy, staged_joint_plan_enabled=True,
        staged_creative_gateway=combined, staged_technical_gateway=technical,
        staged_independent_enabled=True, staged_independent_gateway=independent, skill_adapter=library,
        trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        script = 'A task waits. A worker accepts it.' if restart_step == 'outside_target' else 'A worker accepts a task.'
        project = client.post('/api/projects', json=dict(title='Task queue', script=script)).json()
        started = start(client, project)
        assert started.status_code == 202, started.text
        source_id = started.json()['id']
        workflow = app.state.joint_plan_workflow
        workflow.tick()
        for step in ('script', 'narration', 'storyboard'):
            source = workflow.store.public_operation('local-developer', source_id)
            row = source['staged']['creative_steps'][-1]
            assert row['step'] == step
            confirmed = client.post(f'/api/v1/joint-plan-operations/{source_id}/creative-step/{step}',
                json=dict(action='confirm', expected_output_sha256=row['output_sha256']))
            assert confirmed.status_code == 200, confirmed.text
            workflow.tick()
        source_op = workflow.store.operation(source_id)
        assert source_op['status'] == 'completed' and independent.submits == 3 and technical.submits == 1
        source_version = source_op['version_id']
        if catalog_state is not None:
            path = f'/api/v1/projects/{project["id"]}/joint-plan'
            parent, = client.get(path).json()['versions']
            facts = parent['fact_review']
            revision = client.get(f'/api/projects/{project["id"]}').json()['revision']
            confirmed = client.post(f'{path}/{source_version}/confirm-facts', json=dict(expected_revision=revision,
                review_sha256=facts['review_sha256'], fact_ids=[fact['id'] for fact in facts['facts']]))
            assert confirmed.status_code == 200, confirmed.text
            adopted = client.post(path + '/adopt', json=dict(expected_revision=revision, version_id=source_version,
                                                           expected_head_version_id=None))
            assert adopted.status_code == 200, adopted.text
            assert adopted.json()['scenes']
            catalog_state['active'] = release(2, count=1)
        technical_restart = restart_step in {'technical', 'adopted', 'outside_target'}
        args = dict(refinement=dict(version_id=source_version, notes=['Keep the card near the left edge.']),
            staged_revision=dict(restart_step='technical' if technical_restart else 'storyboard',
                                 shot_id='shot-1'))
        assert start(client, project, key='stale-parent', **args).json()['detail']['code'] == 'revision_conflict'
        project = client.get(f'/api/projects/{project["id"]}').json()
        rejected = start(client, project, key='unknown-target', **dict(args,
            staged_revision=dict(args['staged_revision'], shot_id='unknown')))
        assert rejected.status_code == 422, rejected.text
        child = start(client, project, key='scoped-revision', **args)
        assert child.status_code == 202, child.text
        child_id = child.json()['id']
        assert child_id != source_id
        assert start(client, project, key='scoped-revision', **args).json()['id'] == child_id
        if restart_step == 'route_drift':
            independent.binding = lambda deadline_at: dict(profile='creative', model='changed')
        workflow.tick()
        operation = workflow.store.operation(child_id)
        if restart_step == 'route_drift':
            assert operation['status'] == 'failed'
            assert operation['error'] == 'joint_plan_staged_route_changed'
            assert independent.submits == 3 and technical.submits == 1
            return
        public = workflow.store.public_operation('local-developer', child_id)
        source_rows = source_op['staged']['creative_result']['stages']
        count = 3 if technical_restart else 2
        for row, original in zip(public['staged']['creative_steps'][:count], source_rows):
            assert row['status'] == 'confirmed' and row['job_id'] is None
            assert row['reuse']['parent_version_id'] == source_version
            assert row['output_sha256'] == original['output_sha256']
            assert row['reuse']['child_stage_input_sha256'] != original['input_sha256']
        if restart_step == 'storyboard':
            assert independent.submits == 4 and technical.submits == 1
            assert operation['staged']['independent']['awaiting_step'] == restart_step
            row = public['staged']['creative_steps'][-1]
            assert 'left edge' in row['result']['shots'][0]['visual_description']
            confirmed = client.post(f'/api/v1/joint-plan-operations/{child_id}/creative-step/{restart_step}',
                json=dict(action='confirm', expected_output_sha256=row['output_sha256']))
            assert confirmed.status_code == 200, confirmed.text
        else:
            assert independent.submits == 3 and operation['staged']['phase'] == 'technical'
        workflow.tick()
        done = workflow.store.operation(child_id)
        if restart_step == 'outside_target':
            assert done['status'] == 'failed' and done['error'] == 'joint_plan_refinement_outside_target'
            assert done['version_id'] is None
            assert workflow.store.operation(source_id) == source_op
            return
        assert done['status'] == 'completed' and done['version_id'] != source_version
        assert technical.submits == 2
        assert workflow.store.operation(source_id) == source_op
        if technical_restart:
            source_job, revised_job = list(technical.inputs.values())
            source_wire = StagedGateway('technical').collect(str(uuid4()), digest(source_job), source_job)
            previous = revised_job['technical_revision_source']
            assert previous['shot_selections'] == source_wire['shot_selections']
            assert previous['scene_groups'] == source_wire['scene_groups']
        if catalog_calls is not None:
            assert len(catalog_calls) == 1 and catalog_calls[0][0] == 'active'
            source_catalog, child_catalog = [job['creative_input']['planning_input']['skill_catalog']
                                             for job in technical.inputs.values()]
            assert source_catalog['skills'] == child_catalog['skills']
            assert source_catalog['task_sha256'] != child_catalog['task_sha256']
            assert source_op['staged']['binding']['project_input_sha256'] == done['staged']['binding']['project_input_sha256']
            assert source_op['input_binding_sha256'] != done['input_binding_sha256']
