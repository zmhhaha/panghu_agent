"""The normal joint-plan API keeps the validated creative handoff across jobs."""
from copy import deepcopy

import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import digest
from agent_service.profiles.video_joint_plan_staged_contract import (
    CREATIVE_STAGES, creative_projection, make_creative_result,
)
from video_workbench.app import create_app
from video_workbench.mixed_rendering import default_choices

from test_joint_plan_api import Gateway, start


def creative_result(document):
    source = document['planning_input']['project']['script']
    script = dict(summary='From a request to its execution.', understanding_goal='Explain the queue.',
        visual_style='Blue task cards.', continuity='Follow one card.',
        segments=[dict(segment_id='task', source_scene_ids=[], title='The queue',
            understanding='Tasks wait until a worker is free.', key_points=['Wait', 'Execute'],
            source_quotes=[source], duration_seconds=8)])
    narration = dict(segments=[dict(segment_id='task', narration=source,
        pronunciation={}, duration_seconds=9)])
    storyboard = dict(scenes=[dict(segment_id='task',
        visual_description='A card waits in a row and moves to the worker.',
        visual_steps=['The card enters the queue.', 'A worker pulls the card.'],
        visual_relation='The card cannot enter until the worker becomes free.',
        narration_excerpt=source, spatial_review=None,
        expression='Keep the worker and queue visible together.', delivery_note='')])
    return make_creative_result(document, dict(script=script, narration=narration, storyboard=storyboard))


class StagedGateway(Gateway):
    def __init__(self, step, *, rewrite=False):
        super().__init__()
        self.step = step
        self.rewrite = rewrite
        self.pending = False
        self.inputs = {}

    def binding(self, deadline_at):
        return dict(profile=self.step, revision='1', model='fixture-model')

    def submit(self, operation_id, document, deadline_at, input_ref=None):
        self.inputs[operation_id] = deepcopy(document)
        return super().submit(operation_id, document, deadline_at, input_ref)

    def poll(self, job_id):
        return dict(job_id=job_id, state='running' if self.pending else 'completed')

    def collect(self, job_id, input_sha256, input_document):
        assert input_sha256 == digest(input_document)
        if self.step == 'creative':
            return creative_result(input_document)
        planning = input_document['creative_input']['planning_input']
        result = dict(schema_version='video-joint-plan-result.v2', input_sha256=digest(planning),
            **creative_projection(input_document), method_decision=None, warnings=[])
        for scene in result['scenes']:
            scene['rendering_choices'] = default_choices(planning['allowed_engines'])
            scene['expression'] += '\nUse the admitted path for both layers.'
        if self.rewrite:
            result['scenes'][0]['title'] = 'A different script'
        return result


@pytest.mark.parametrize('rewrite', [False, True])
def test_staged_jobs_use_frozen_creative_handoff(tmp_path, rewrite):
    legacy = Gateway()
    creative = StagedGateway('creative')
    technical = StagedGateway('technical', rewrite=rewrite)
    app = create_app(db_path=tmp_path / 'db', local_mode=True, background=False,
        joint_plan_enabled=True, joint_plan_gateway=legacy, staged_joint_plan_enabled=True,
        staged_creative_gateway=creative, staged_technical_gateway=technical, trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='Task queue',
            script='A task enters the queue. A worker accepts it.', style='Clean diagrams')).json()
        fields = dict(brief=dict(audience='', goal='Explain the queue.', tone='conversational'))
        response = start(client, project, **fields)
        assert response.status_code == 202, response.text
        operation_id = response.json()['id']
        store = app.state.joint_plan_store
        workflow = app.state.joint_plan_workflow

        creative.pending = True
        workflow.tick()
        assert creative.submits == 1 and technical.submits == 0
        creative.pending = False
        workflow.tick()
        after_creative = store.operation(operation_id)
        assert after_creative['staged']['phase'] == 'technical'
        assert after_creative['version_id'] is None and technical.submits == 0
        saved = after_creative['staged']['creative_result']
        assert [row['step'] for row in saved['stages']] == list(CREATIVE_STAGES)
        assert digest(saved) == after_creative['staged']['creative_result_sha256']

        workflow.tick()
        operation = store.operation(operation_id)
        assert len(creative.inputs) == len(technical.inputs) == 1
        assert next(iter(technical.inputs.values()))['creative_result'] == saved
        assert operation['staged']['creative_input_sha256'] == digest(next(iter(creative.inputs.values())))
        assert operation['staged']['technical_input_sha256'] == digest(next(iter(technical.inputs.values())))
        assert legacy.submits == 0

        if rewrite:
            assert operation['status'] == 'failed'
            assert operation['error'] == 'joint_plan_technical_changed_creative'
            assert operation['version_id'] is None
        else:
            assert operation['status'] == 'completed'
            candidate = store.version('local-developer', operation['version_id'])
            assert candidate['result']['scenes'][0]['title'] == saved['stages'][0]['result']['segments'][0]['title']
            assert candidate['result']['scenes'][0]['duration_seconds'] == 9
            assert candidate['staged']['technical_job_id'] == operation['job_id']
            assert candidate['input_sha256'] == digest(operation['document'])

        replay = start(client, project, **fields)
        assert replay.status_code == 202 and replay.json()['id'] == operation_id
        assert creative.submits == technical.submits == 1
