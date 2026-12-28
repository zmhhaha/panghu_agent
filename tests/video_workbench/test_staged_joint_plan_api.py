"""The normal joint-plan API keeps the validated creative handoff across jobs."""
from copy import deepcopy
import json
import time
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from agent_service.artifacts import frozen_manifest
from agent_service.client import AgentClient
from agent_service.contracts import ServiceError, canonical_bytes, digest
from agent_service.profiles.video_joint_plan_staged import CREATIVE_PARTIAL_NAME
from agent_service.profiles.video_joint_plan_staged_contract import (
    CREATIVE_STAGES, MULTI_SHOT_INSTRUCTION_REVISIONS, TECHNICAL_RESULT_SCHEMA, VISUAL_CONTINUITY_INSTRUCTION_REVISION,
    creative_projection, make_creative_input, make_creative_partial_result,
    make_creative_result, make_creative_step_input, make_technical_input,
)
from agent_service.profiles.video_joint_plan_staged_scenes import visual_setting_sha256
from video_workbench.animation_skill_production import SkillProductionAdapter
from video_workbench.app import create_app
from video_workbench.joint_plan_gateway import (
    StagedJointPlanCreativeGateway, StagedJointPlanCreativeStepGateway, StagedJointPlanTechnicalGateway,
)
from video_workbench.mixed_rendering import default_choices, planning_method_task
from video_workbench.scene_review_continuation import MODEL_LIMIT_CAPABILITY

from test_joint_plan_api import Gateway, start
from test_joint_plan_gateway import document as planning_fixture
from test_skill_production_gateway import Peer, TOKEN


def creative_result(document, *, split=False):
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
    revision = document['binding'].get('instruction_revision')
    if revision in MULTI_SHOT_INSTRUCTION_REVISIONS:
        boundaries = [0, source.index('. ') + 2, len(source)] if split else [0, len(source)]
        board = {key: value for key, value in storyboard['scenes'][0].items() if key != 'narration_excerpt'}
        shots = []
        for index, (start, end) in enumerate(zip(boundaries, boundaries[1:]), 1):
            number = len(boundaries) - 1
            shot_start, shot_end = 9 * (index - 1) / number, 9 * index / number
            shots.append(dict(board, shot_id=f'shot-{index}', start_seconds=shot_start, end_seconds=shot_end,
                narration_start=start, narration_end=end, technique_priority='ordinary', technique_reason='',
                cue=dict(id=f'cue-{index}', start=start, end=end,
                         excerpt=source[start:end], at_seconds=shot_start + 1)))
        storyboard = dict(shots=shots)
        if revision == VISUAL_CONTINUITY_INSTRUCTION_REVISION:
            storyboard['visual_setting_sha256'] = visual_setting_sha256(document['planning_input'], script)
            state = dict(objects='Blue task card', lighting='Even desk light', palette='Blue and white',
                         typography='Plain black labels')
            for shot in shots:
                shot.update(entry_state=state, exit_state=state, change_reason='')
    return make_creative_result(document, dict(script=script, narration=narration, storyboard=storyboard))


def direct_track(shots):
    return dict(guide=dict(style='Blue task cards', continuity='Hold screen direction', assets=[]), lead='',
                shots=[dict(shot_id=shot['shot_id'], action='Show the movement', blocking='Left to right',
                            camera='Wide', actor=False, uses=[], handoff='Hold pose') for shot in shots])


def test_single_shot_edit_keeps_other_director_notes_locked():
    from video_workbench.joint_plan_store import JointPlanStore

    shots = [dict(segment_id='s', shot_id=name) for name in ('open', 'close')]
    original = dict(shots=shots, direction=direct_track(shots))
    feedback = dict(previous_result=original, segment_id='s', shot_id='open')
    change = deepcopy(original)
    change['direction']['shots'][0]['camera'] = 'Low'
    JointPlanStore._validate_targeted_step_revision('storyboard', change, feedback)
    change['direction']['shots'][1]['camera'] = 'High'
    with pytest.raises(ServiceError, match='outside_target'):
        JointPlanStore._validate_targeted_step_revision('storyboard', change, feedback)


class StagedGateway(Gateway):
    def __init__(self, step, *, rewrite=False, recording='single'):
        super().__init__()
        self.step = step
        self.rewrite = rewrite
        self.recording = recording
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
            return creative_result(input_document, split=self.recording != 'single')
        planning = input_document['creative_input']['planning_input']
        if input_document['creative_input']['binding'].get('instruction_revision') in MULTI_SHOT_INSTRUCTION_REVISIONS:
            stages = {row['step']: row['result'] for row in input_document['creative_result']['stages']}
            shots = stages['storyboard']['shots']
            recording = stages['narration']['segments'][0]['narration']
            choices = default_choices(planning['allowed_engines'])
            mode = 'shared' if self.recording == 'shared' else 'independent'
            groups = [dict(shot_ids=[row['shot_id']],
                narration_start=0 if mode == 'shared' else row['narration_start'],
                narration_end=len(recording) if mode == 'shared' else row['narration_end'],
                recording_mode=mode, rendering_choices=choices, options=[
                    dict(engine=option['engine'], reason='The assigned shot can use this module.',
                         case_package_sha256=None) for option in choices['options']
                ]) for row in shots]
            directed = 'direction' in stages['storyboard']
            return dict(schema_version=TECHNICAL_RESULT_SCHEMA,
                **({'direction_work':dict(depth='direct',reason='No separate components')} if directed else {}),
                input_sha256='0' * 64 if self.rewrite else input_sha256,
                shot_selections=[dict(shot_id=row['shot_id'], rendering_choices=choices, layers=[],
                    resource_needs=[], implementation='Keep the card legible.') for row in shots],
                scene_groups=groups, skill_decisions=[], warnings=[], skill_tool_evidence_sha256='a' * 64)
        result = dict(schema_version='video-joint-plan-result.v2', input_sha256=digest(planning),
            **creative_projection(input_document), method_decision=None, warnings=[])
        for scene in result['scenes']:
            scene['rendering_choices'] = default_choices(planning['allowed_engines'])
            scene['expression'] += '\nUse the admitted path for both layers.'
        if self.rewrite:
            result['scenes'][0]['title'] = 'A different script'
        return result


@pytest.mark.parametrize('rewrite', [False, True])
@pytest.mark.parametrize('lost_technical_response', [False, True])
def test_staged_jobs_use_frozen_creative_handoff(tmp_path, rewrite, lost_technical_response):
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

        technical.lose_response = lost_technical_response
        workflow.tick()
        if lost_technical_response:
            uncertain = store.operation(operation_id)
            assert uncertain['status'] == 'submitting' and uncertain['job_id'] is None
            assert uncertain['error'] == 'submission_uncertain'
            assert uncertain['staged']['phase'] == 'technical'
            workflow.tick()
        operation = store.operation(operation_id)
        assert len(creative.inputs) == len(technical.inputs) == 1
        assert next(iter(technical.inputs.values()))['creative_result'] == saved
        from agent_service.profiles.video_joint_plan_direction import ACTOR_STAGING_GUIDANCE
        creative_input = next(iter(creative.inputs.values()))
        technical_input = next(iter(technical.inputs.values()))['creative_input']
        assert creative_input['binding']['actor_staging_guidance'] == ACTOR_STAGING_GUIDANCE
        assert technical_input == creative_input
        assert creative_input['planning_input'] == operation['document']
        assert creative_input['planning_input']['project']['script'] == 'A task enters the queue. A worker accepts it.'
        assert operation['staged']['creative_input_sha256'] == digest(next(iter(creative.inputs.values())))
        assert operation['staged']['technical_input_sha256'] == digest(next(iter(technical.inputs.values())))
        assert legacy.submits == 0

        if rewrite:
            assert operation['status'] == 'failed'
            assert operation['error'] in {
                'joint_plan_technical_changed_creative', 'joint_plan_input_binding_mismatch',
            }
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



@pytest.mark.parametrize('wiki_enabled, wrong_excerpt', [(True, False), (True, True), (False, False)])
def test_staged_candidate_binds_wikiskill_to_validated_step(tmp_path, wiki_enabled, wrong_excerpt):
    from test_staged_plan_sound_references import SoundEngine
    from video_workbench.sound_learning_service import SoundLearningService

    sound = SoundLearningService(tmp_path / 'sound.db', SoundEngine())
    sound.submit_source('local-developer', 'source', 'https://www.bilibili.com/video/BV1xx411c7mD/',
                        ['narration', 'sound_effects'])
    assert sound.advance()

    class CreativeGateway(StagedGateway):
        def collect(self, job_id, input_sha256, input_document):
            saved = super().collect(job_id, input_sha256, input_document)
            outputs = {row['step']: row['result'] for row in saved['stages']}
            for step, library in [('narration', 'sound_narration'), ('storyboard', 'sound_effects')]:
                sources = input_document['binding']['sound_references']
                if not sources:
                    continue
                source = next(row for row in sources if row['library'] == library)
                excerpt = (outputs['narration']['segments'][0]['narration'] if step == 'narration'
                           else outputs['storyboard'].get('shots', outputs['storyboard'].get('scenes'))[0]['visual_steps'][0])
                outputs[step]['wikiskill_uses'] = [dict(id=source['id'], library=library, segment_id='task',
                    excerpt='Changed after adoption.' if wrong_excerpt else excerpt,
                    reason='Place the transition at the visible change.')]
            return make_creative_result(input_document, outputs)

    creative, technical = CreativeGateway('creative'), StagedGateway('technical')
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False, sound_learning=sound,
        joint_plan_enabled=True, joint_plan_gateway=Gateway(), staged_joint_plan_enabled=True,
        staged_creative_gateway=creative, staged_technical_gateway=technical, trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='Task queue',
            script='A worker accepts a task.', style='Clean diagrams')).json()
        started = start(client, project, use_wikiskill=wiki_enabled)
        assert started.status_code == 202, started.text
        workflow = app.state.joint_plan_workflow
        workflow.tick()
        workflow.tick()
        document, = creative.inputs.values()
        binding = document['binding']
        assert binding['use_wikiskill'] is wiki_enabled
        assert bool(binding['sound_references']) is wiki_enabled
        state = client.get(f'/api/projects/{project["id"]}/joint-plan').json()
        if wrong_excerpt:
            assert state['operation']['error'] == 'joint_plan_wikiskill_use_excerpt_mismatch'
            assert state['versions'] == [] and technical.submits == 0
            return
        version, = state['versions']
        uses = version.get('staged_wikiskill_uses', [])
        if wiki_enabled:
            assert [row['step'] for row in uses] == ['narration', 'storyboard']
            frozen = {row['id']: row for row in binding['sound_references']}
            submitted, = technical.inputs.values()
            stage_digests = {row['step']: row['output_sha256'] for row in submitted['creative_result']['stages']}
            for use in uses:
                assert use['source_sha256'] == frozen[use['id']]['sha256']
                assert use['stage_output_sha256'] == stage_digests[use['step']]
                assert use['source']['evidence']['state'] == 'source_observation'
        else:
            assert uses == []



@pytest.mark.parametrize('recording', ['independent', 'shared'])
def test_staged_candidate_projects_scenes_and_fences_shared_draft(tmp_path, recording):
    creative = StagedGateway('creative', recording=recording)
    technical = StagedGateway('technical', recording=recording)
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False,
        joint_plan_enabled=True, joint_plan_gateway=Gateway(), staged_joint_plan_enabled=True,
        staged_creative_gateway=creative, staged_technical_gateway=technical, trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        script = 'A task enters the queue. A worker accepts it.'
        project = client.post('/api/projects', json=dict(title='Task queue', script=script, style='Clean diagrams')).json()
        started = start(client, project)
        assert started.status_code == 202, started.text
        app.state.joint_plan_workflow.tick()
        app.state.joint_plan_workflow.tick()
        operation = app.state.joint_plan_store.operation(started.json()['id'])
        assert operation['status'] == 'completed', operation.get('error')
        path = f'/api/v1/projects/{project["id"]}/joint-plan'
        version, = client.get(path).json()['versions']
        checked = version['staged_adaptation']
        mapping = checked['mapping']
        revision = client.get(f'/api/v1/projects/{project["id"]}').json()['revision']
        adoption = dict(expected_revision=revision, version_id=version['id'], expected_head_version_id=None)
        assert [row['segment_id'] for row in mapping['scenes']] == ['task', 'task']
        assert [row['shot_ids'] for row in mapping['scenes']] == [['shot-1'], ['shot-2']]
        if recording == 'shared':
            assert mapping['status'] == 'pending_adaptation' and version['adoptable'] is False
            confirm = f'{path}/{version["id"]}/confirm-draft'
            body = dict(expected_revision=revision, draft_sha256='0' * 64)
            assert client.post(confirm, json=body).status_code == 409
            body['draft_sha256'] = checked['draft_sha256']
            confirmed = client.post(confirm, json=body)
            assert confirmed.status_code == 200, confirmed.text
            assert client.post(confirm, json=body).json() == confirmed.json()
            denied = client.post(path + '/adopt', json=adoption)
            assert denied.status_code == 409
            assert denied.json()['detail']['code'] == 'joint_plan_production_adaptation_pending'
        else:
            assert mapping['status'] == 'ready' and version['adoptable'] is False
            assert ''.join(row['narration'] for row in version['result']['scenes']) == script
            denied = client.post(path + '/adopt', json=adoption)
            assert denied.status_code == 409
            assert denied.json()['detail']['code'] == 'joint_plan_fact_confirmation_pending'
            facts = version['fact_review']
            fact, = facts['facts']
            assert fact['quote'] == script and fact['segment_id'] == 'task'
            confirm = f'{path}/{version["id"]}/confirm-facts'
            body = dict(expected_revision=revision, review_sha256='0' * 64, fact_ids=[fact['id']])
            assert client.post(confirm, json=body).status_code == 409
            body['review_sha256'] = facts['review_sha256']
            confirmed = client.post(confirm, json=body)
            assert confirmed.status_code == 200, confirmed.text
            assert confirmed.json()['status'] == 'confirmed'
            assert client.post(confirm, json=body).json() == confirmed.json()
            adopted = client.post(path + '/adopt', json=adoption)
            assert adopted.status_code == 200, adopted.text
            production = adopted.json()
            adopted_mapping = production['joint_plan']['scene_adaptation']['scenes']
            assert [row['project_scene_id'] for row in adopted_mapping] == [row['id'] for row in production['scenes']]



@pytest.mark.parametrize('editorial_confirmation', [False, True])
def test_staged_fact_gate_holds_resources_until_confirmation(tmp_path, editorial_confirmation):
    from test_joint_plan_api import EditorialGateway
    from test_resource_planning import ResourceGateway

    class Reviewer(EditorialGateway):
        def collect(self, job_id, checksum, document):
            result = super().collect(job_id, checksum, document)
            if editorial_confirmation:
                facts = document['draft']['staged_context']['facts']
                result['fact_confirmations'] = [
                    {key: row[key] for key in ('id', 'binding_sha256')} for row in facts
                ]
            return result

    reviewer = Reviewer('approve')
    resources = ResourceGateway()
    resources.with_node = False
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False,
        joint_plan_enabled=True, joint_plan_gateway=Gateway(), staged_joint_plan_enabled=True,
        staged_creative_gateway=StagedGateway('creative'), staged_technical_gateway=StagedGateway('technical'),
        joint_plan_editorial_gateway=reviewer, joint_plan_editorial_enabled=True,
        resource_planning_gateway=resources, resource_producer_catalog=lambda owner: [], trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        project = client.post('/api/projects', json=dict(title='Task queue',
            script='任务先进入队列。', style='Clean diagrams')).json()
        started = start(client, project, brief=dict(goal='理解队列'))
        assert started.status_code == 202, started.text
        workflow = app.state.joint_plan_workflow
        for _ in range(3):
            workflow.tick()
        current = workflow.store.operation(started.json()['id'])
        candidate = workflow.store.version('local-developer', current['version_id'])
        assert candidate['editorial_review']['status'] == 'approved'
        assert resources.submissions == 0
        fact, = candidate['fact_review']['facts']
        if editorial_confirmation:
            assert fact['confirmation']['basis'] == 'editorial'
        else:
            assert candidate['resource_planning']['status'] == 'waiting_facts'
            assert 'confirmation' not in fact and 'resource_planning' not in current
            assert candidate['adoptable'] is False
            path = f'/api/v1/projects/{project["id"]}'
            revision = client.get(path).json()['revision']
            request = dict(expected_revision=revision, review_sha256=candidate['fact_review']['review_sha256'],
                           fact_ids=[fact['id']])
            result = client.post(f'{path}/joint-plan/{candidate["id"]}/confirm-facts', json=request)
            assert result.status_code == 200, result.text
            assert result.json()['facts'][0]['confirmation']['basis'] == 'human'
        workflow.tick()
        finished = workflow.store.version('local-developer', candidate['id'])
        assert resources.submissions == 1 and finished['adoptable']
        assert finished['resource_planning']['status'] == 'completed'


@pytest.mark.parametrize('bounds', [[8, 10], [10, 12]])
def test_confirmed_brief_locks_and_duration_apply_to_staged_candidate(tmp_path, bounds):
    creative, technical = StagedGateway('creative'), StagedGateway('technical')
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False,
        motion_enabled=True, joint_plan_enabled=True, joint_plan_gateway=Gateway(), staged_joint_plan_enabled=True,
        staged_creative_gateway=creative, staged_technical_gateway=technical, trusted_hosts={'testserver'})
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        script = 'A task enters the queue.'
        project = client.post('/api/projects', json=dict(title='Task queue', script=script)).json()
        path = f'/api/projects/{project["id"]}/workflow'
        locked = dict(id='queue-first', kind='quote', quote=script,
                      source=dict(kind='project_script', start=0, end=len(script)))
        payload = dict(expected_revision=project['revision'], script=script, style='',
                       locked_facts=[locked], duration_range_seconds=bounds)
        rejected = client.patch(path + '/brief', json=dict(payload,
            locked_facts=[dict(locked, source=dict(locked['source'], end=len(script) - 1))]))
        assert rejected.status_code == 422
        assert rejected.json()['detail']['code'] == 'joint_plan_locked_fact_source_mismatch'
        updated = client.patch(path + '/brief', json=payload)
        assert updated.status_code == 200, updated.text
        draft = updated.json()['project']
        assert draft['workflow_brief_confirmed'] is False
        confirmed = client.post(path + '/confirm-brief', json=dict(expected_revision=draft['revision']))
        assert confirmed.status_code == 200, confirmed.text
        started = start(client, confirmed.json()['project'])
        assert started.status_code == 202, started.text
        app.state.joint_plan_workflow.tick()
        app.state.joint_plan_workflow.tick()
        document, = creative.inputs.values()
        assert document['binding']['locked_facts'] == [locked]
        assert document['binding']['duration_range_seconds'] == bounds
        result = client.get(f'/api/projects/{project["id"]}/joint-plan').json()
        if bounds[0] > 9:
            assert result['operation']['error'] == 'joint_plan_staged_duration_outside_brief'
            assert not result['versions']
            return
        version, = result['versions']
        fact, = version['fact_review']['facts']
        assert fact['locked_fact'] == dict(id='queue-first', kind='quote')
        assert fact['carrier'] == 'narration'

def staged_profile(peer, gateway_class):
    peer.profile.update(profile=gateway_class.profile, engine='pi', runtime_revision='fixture',
        image_digest='sha256:' + 'a' * 64, execution_binding=dict(sha256='b' * 64, model_policy_sha256='c' * 64),
        model_request_limits=deepcopy(MODEL_LIMIT_CAPABILITY))


@pytest.mark.parametrize('gateway_class',[StagedJointPlanCreativeStepGateway, StagedJointPlanTechnicalGateway])
def test_director_preflight_requires_pi(gateway_class,tmp_path):
    peer = Peer()
    staged_profile(peer, gateway_class)
    peer.profile.update(engine='other')
    with AgentClient('http://agent.invalid', TOKEN, transport=httpx.MockTransport(peer)) as agent:
        adapter = SkillProductionAdapter(lambda owner: [], None, tmp_path / 'skill-freezes.db')
        gateway = gateway_class(agent,adapter) if gateway_class is StagedJointPlanTechnicalGateway else gateway_class(agent)
        with pytest.raises(ServiceError,match='joint_plan_staged_pi_required'):
            gateway.binding(time.time()+60)


@pytest.mark.parametrize('step, route_limit, remaining, expected_timeout', [
    ('script', 1800, 3600, 1200), ('narration', 1800, 3600, 1200),
    ('script', 900, 3600, 900), ('narration', 1800, 313, 313),
    ('storyboard', 3600, 3600, 1800), ('storyboard', 900, 3600, 900),
    ('storyboard', 1800, 313, 313),
])
@pytest.mark.parametrize('revision', [False, True], ids=['initial', 'revision'])
def test_independent_planning_shares_output_ceiling_and_respects_deadlines(
        step, route_limit, remaining, expected_timeout, revision):
    planning = dict(planning_fixture(), schema_version='video-joint-plan-input.v2')
    creative_input = make_creative_input(planning, {'project_id': 'fixture'})
    creative = creative_result(creative_input)
    prior = {row['step']: row['result'] for row in creative['stages'][:CREATIVE_STAGES.index(step)]}
    feedback = (dict(previous_result=creative['stages'][CREATIVE_STAGES.index(step)]['result'],
                     notes=['Clarify the opening.']) if revision else None)
    document = make_creative_step_input(creative_input, step, prior, feedback)
    peer = Peer()
    staged_profile(peer, StagedJointPlanCreativeStepGateway)
    peer.profile['max_timeout_seconds'] = route_limit
    with AgentClient('http://agent.invalid', TOKEN, transport=httpx.MockTransport(peer)) as agent:
        gateway = StagedJointPlanCreativeStepGateway(agent)
        uploaded = gateway.upload(document)
        deadline = time.time() + remaining
        gateway.submit('operation-1', document, deadline, uploaded)
    assert peer.request['model_limits'] == dict(max_requests=8, max_output_tokens=65_536)
    assert peer.request['timeout_seconds'] == expected_timeout
    assert peer.request['execution_deadline_at'] == deadline


@pytest.mark.parametrize('outcome', ['budget', 'timeout', 'unproven', 'wrong_reason', 'cancelled'])
def test_staged_workbench_commits_only_verified_partial_result(tmp_path, outcome):
    peer = Peer()
    staged_profile(peer, StagedJointPlanCreativeGateway)
    technical = StagedGateway('technical')
    with AgentClient('http://agent.invalid', TOKEN, transport=httpx.MockTransport(peer)) as agent:
        creative = StagedJointPlanCreativeGateway(agent)
        app = create_app(db_path=tmp_path / 'db', local_mode=True, background=False,
            joint_plan_enabled=True, joint_plan_gateway=Gateway(), staged_joint_plan_enabled=True,
            staged_creative_gateway=creative, staged_technical_gateway=technical, trusted_hosts={'testserver'})
        with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
            client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
            project = client.post('/api/projects', json=dict(title='Task queue',
                script='A worker accepts a task.', style='Clean diagrams')).json()
            started = start(client, project)
            assert started.status_code == 202, started.text
            operation_id = started.json()['id']
            workflow, store = app.state.joint_plan_workflow, app.state.joint_plan_store

            workflow.tick()
            op = store.operation(operation_id)
            assert peer.request['model_limits'] == dict(max_requests=24, max_output_tokens=65_536)
            creative_input = json.loads(peer.uploads[creative.input_name])
            stopped_code = 'creative_step_timed_out' if outcome == 'timeout' else 'model_step_budget_exhausted'
            blocked_step = 'script' if outcome == 'timeout' else 'narration'
            outputs = {} if outcome == 'timeout' else {'script': creative_result(creative_input)['stages'][0]['result']}
            artifact_reason = 'creative_step_timed_out' if outcome == 'wrong_reason' else stopped_code
            partial = make_creative_partial_result(creative_input, outputs, blocked_step, artifact_reason)
            artifact_id, attempt_id = str(uuid4()), str(uuid4())
            raw = canonical_bytes(partial)
            peer.contents[artifact_id] = raw
            peer.manifest = frozen_manifest(op['job_id'], attempt_id, [
                dict(artifact_id=artifact_id, name=CREATIVE_PARTIAL_NAME, size=len(raw), sha256=digest(partial)),
            ])
            peer.job.update(state='needs_input', error_code=stopped_code, attempt=dict(attempt_id=attempt_id, fence=1),
                pins=op['staged']['binding']['agent_routes']['creative'],
                artifact_manifest_sha256=peer.manifest['sha256'], stop_proven=outcome != 'unproven',
                stop_proof=dict(stop_proven=True, attempt_id=attempt_id, fence=1, request_sha256='d' * 64,
                    result_sha256='e' * 64, resource_ids=['fixture-writer'], observed_at=1000.0))
            if outcome == 'cancelled':
                assert client.post(f'/api/joint-plan-operations/{operation_id}/cancel').status_code == 200

            workflow.tick()
            saved = store.operation(operation_id)
            public = client.get(f'/api/projects/{project["id"]}/joint-plan').json()
            assert public['versions'] == [] and saved['version_id'] is None
            assert saved['staged']['phase'] == 'creative' and 'technical_input_sha256' not in saved['staged']
            if outcome in {'budget', 'timeout'}:
                assert saved['status'] == 'needs_input' and saved['error'] == stopped_code
                receipt = dict(job_id=op['job_id'], attempt_id=attempt_id,
                    manifest_sha256=peer.manifest['sha256'], artifact_sha256=digest(partial))
                assert saved['staged']['creative_partial'] == dict(
                    result=partial, result_sha256=digest(partial), receipt=receipt)
                assert public['operation']['staged']['creative_partial'] == dict(blocked_step=blocked_step,
                    reason=stopped_code, completed_steps=list(outputs), result_sha256=digest(partial), receipt=receipt)
            else:
                assert saved['status'] == ('cancelled' if outcome == 'cancelled' else 'failed')
                assert 'creative_partial' not in saved['staged']
            if outcome in {'cancelled', 'unproven'}:
                assert peer.count('GET', f'/v1/jobs/{op["job_id"]}/artifact-manifest') == 0

            assert start(client, project).json()['id'] == operation_id
            workflow.tick()
            assert store.operation(operation_id) == saved
            assert peer.count('POST', '/v1/jobs') == 1 and technical.submits == 0


@pytest.mark.parametrize('stage, max_requests', [('creative', 24), ('technical', 16)])
def test_staged_admission_requires_job_model_limit_capability(tmp_path, stage, max_requests):
    planning = dict(planning_fixture(), schema_version='video-joint-plan-input.v2')
    adapter = SkillProductionAdapter(lambda owner: [], None, tmp_path / 'skill-freezes.db')
    if stage == 'technical':
        delivery = adapter.freeze('alice', 'operation-1', planning_method_task(planning), planning['allowed_engines'])
        planning['skill_catalog'] = delivery['catalog']
    creative_input = make_creative_input(planning, {'project_id': 'fixture'})
    peer = Peer()
    with AgentClient('http://agent.invalid', TOKEN, transport=httpx.MockTransport(peer)) as agent:
        if stage == 'creative':
            gateway, document = StagedJointPlanCreativeGateway(agent), creative_input
        else:
            gateway = StagedJointPlanTechnicalGateway(agent, adapter)
            document = make_technical_input(creative_input, creative_result(creative_input))
        staged_profile(peer, type(gateway))
        uploaded = gateway.upload(document)
        deadline = time.time() + 600
        peer.profile.pop('model_request_limits')
        with pytest.raises(ServiceError, match='joint_plan_model_request_limits_unavailable'):
            gateway.submit('operation-1', document, deadline, uploaded)
        assert peer.count('POST', '/v1/jobs') == 0
        peer.profile['model_request_limits'] = deepcopy(MODEL_LIMIT_CAPABILITY)
        gateway.submit('operation-1', document, deadline, uploaded)
    assert peer.request['model_limits'] == dict(max_requests=max_requests, max_output_tokens=65_536)
