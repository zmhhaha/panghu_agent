"""Exercise the normal HTTP path for a frozen no-narration brief."""
from copy import deepcopy
from types import SimpleNamespace
import pytest

from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_joint_plan_staged import technical_task, SILENT_PREFAB_PROMPT_SHA256S, SILENT_PROMPT_SHA256S
from agent_service.profiles.video_joint_plan_silent_contract import SILENT_PREFAB_RESULT_SCHEMA
from agent_service.profiles.video_joint_plan_staged_contract import make_creative_step_result
from agent_service.profiles.video_joint_plan_staged_scenes import visual_setting_sha256
from test_joint_plan_api import Gateway, start
from test_film_creation_revision_input import reconfigure
from test_production_film_runs import env, OWNER
from test_staged_joint_plan_api import StagedGateway, direct_track
from test_staged_silent_candidate import staged
from video_workbench.app import create_app
from video_workbench.direction_studio import adopted_direction
from video_workbench.mixed_rendering import default_choices
from video_workbench.python2d_renderer import example_recipe
from video_workbench.staged_silent_candidate import CANDIDATE_SCHEMA, SKIPPED_NARRATION, make_silent_candidate


def test_silent_late_actor_handoff_keeps_opening_svg_and_routes_only_the_performance_to_canvas(staged):
    content, outputs = staged
    content['planning_input']['allowed_engines'].append('canvas')
    caps = content['rendering_capabilities']
    caps['available_engines'].append('canvas')
    caps['routes'].append(dict(caps['routes'][0], engine='canvas'))
    board, tech = outputs['storyboard'], outputs['technical']
    board['direction'] = dict(direct_track(board['shots']), lead='Child receiving the task card')
    board['direction']['shots'][-1]['actor'] = True
    tech['direction_work'] = dict(depth='performance', reason='Only the last shot has a performer')
    tech['shot_selections'][-1]['rendering_choices'] = default_choices(['canvas'])
    tech['scene_groups'][-1]['rendering_choices'] = default_choices(['canvas'])
    tech['scene_groups'][-1]['options'][0]['engine'] = 'canvas'
    handoff = make_silent_candidate(content, outputs)['handoff']
    project = dict(joint_plan=dict(direction=handoff['direction']),
                   scenes=[dict(id=s['scene_id'], title=s['title']) for s in handoff['film']['scenes']])
    frozen = adopted_direction(project)
    assert frozen == handoff['direction']
    assert [r['actor'] for r in frozen['plan']['scenes']] == [False, True]
    assert [s['at'] for s in frozen['plan']['scenes'][0]['shots']] == [0, 0.5]
    assert handoff['resource_placements'][0]['scene_id'] == project['scenes'][0]['id']


class SilentCreativeGateway(StagedGateway):
    def __init__(self, outputs):
        super().__init__('creative')
        self.outputs = outputs

    def collect(self, job_id, input_sha256, document):
        assert input_sha256 == digest(document)
        step = document['step']
        creative = document['creative_input']
        assert creative['binding']['silent_brief'] == dict(audio_mode='silent', duration_range_frames=[90, 100])
        if 'silent_python2d' in creative['binding']:
            assert 'Python2D can supply' in creative['planning_input']['instruction']
        assert step in {'script', 'storyboard'}
        direction = creative['binding']['whole_film_direction']
        assert 'narration' not in direction and '无声' in direction['storyboard']
        output = deepcopy(self.outputs[step])
        if step == 'storyboard':
            output['direction'] = direct_track(output['shots'])
            assert document['prior'][1]['result'] == SKIPPED_NARRATION
            output['visual_setting_sha256'] = visual_setting_sha256(
                creative['planning_input'], document['prior'][0]['result'])
        return make_creative_step_result(document, output)


class SilentTechnicalGateway(StagedGateway):
    def __init__(self, output):
        super().__init__('technical')
        self.output = output

    def collect(self, job_id, input_sha256, document):
        assert input_sha256 == digest(document)
        binding = document['creative_input']['binding']
        task = technical_task(document, input_sha256)
        if 'silent_python2d' in binding:
            assert binding['silent_prompt_sha256s'] == SILENT_PREFAB_PROMPT_SHA256S
            assert not binding['silent_manim_available']
            assert task['silent_prefab_revision'] == SILENT_PREFAB_PROMPT_SHA256S['technical']
            assert 'resource_goals' in binding['silent_python2d']['description']
            return dict(deepcopy(self.output), schema_version=SILENT_PREFAB_RESULT_SCHEMA,
                direction_work=dict(depth='direct', reason='Draw in the shot'),
                input_sha256=input_sha256, resource_goals=dict(card=dict(producer='python2d',
                    objective='Highlight the card', recipe=example_recipe(80, 48, 9, backend='skia'))),
                skill_decisions=[], warnings=[], skill_tool_evidence_sha256='e' * 64)
        assert binding['silent_prompt_sha256s'] == SILENT_PROMPT_SHA256S
        assert 'silent_prefab_revision' not in task
        return dict(deepcopy(self.output), schema_version='video-joint-plan-silent-technical-result.v1',
            direction_work=dict(depth='direct',reason='Draw in the shot'),
            input_sha256=input_sha256, resource_placements=[], resource_goals={}, skill_decisions=[],
            warnings=[], skill_tool_evidence_sha256='e' * 64)


@pytest.mark.parametrize('review_enabled', [False, True])
def test_silent_brief_dispatches_visual_steps_and_adopts_the_frozen_film(staged, env, monkeypatch, tmp_path, review_enabled):
    _silent_workflow(staged, env, monkeypatch, tmp_path, review_enabled=review_enabled, prefabs=False)


def test_silent_brief_automatically_selects_frozen_python2d_offer(staged, env, monkeypatch, tmp_path):
    _silent_workflow(staged, env, monkeypatch, tmp_path, review_enabled=False, prefabs=True)


def _silent_workflow(staged, env, monkeypatch, tmp_path, *, review_enabled, prefabs):
    from test_split_plan_editorial import Reviewer
    reviewer = Reviewer(tmp_path) if review_enabled else None
    content, outputs = staged
    creative = SilentCreativeGateway(outputs)
    technical = SilentTechnicalGateway(outputs['technical'])
    legacy, combined = Gateway(), StagedGateway('creative')
    env.facade.creation = env.creation = reconfigure(env, profile_revision='2')
    env.facade.identity = env.creation.configuration_sha256
    env.facade.git_preview_available = False
    env.facade.stop = lambda: None
    def unavailable_manim(owner):
        raise ServiceError('manim_unavailable', 503)
    env.facade.preflight_resources = unavailable_manim
    options = dict(resource_planning_gateway=object(),
                   python2d_renderer=SimpleNamespace(probe=lambda: None, identity={'test': True})) if prefabs else {}
    app = create_app(db_path=env.store.path, local_mode=True, background=False, motion_enabled=True,
        joint_plan_enabled=True, joint_plan_gateway=legacy, staged_joint_plan_enabled=True,
        staged_creative_gateway=combined, staged_technical_gateway=technical,
        staged_independent_enabled=True, staged_independent_gateway=creative, staged_silent_enabled=True,
        joint_plan_editorial_enabled=review_enabled, joint_plan_editorial_gateway=reviewer,
        production_runs_enabled=True, film_creation=env.facade,
        trusted_hosts={'testserver'}, **options)
    store = app.state.joint_plan_store
    monkeypatch.setattr(store, 'recording_first_enabled', True)
    monkeypatch.setattr(store, '_rendering_capabilities', lambda *_, **__: content['rendering_capabilities'])
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        session = client.get('/api/session').json()
        client.headers['X-CSRF-Token'] = session['csrf_token']
        assert session['staged_silent_joint_plan_enabled']
        source = content['planning_input']['project']
        project = client.post('/api/projects', json=dict(title=source['title'], script=source['script'],
            style=source['style'], production_mode='motion', workflow_mode='manual', audio_mode='silent')).json()
        path = '/api/projects/' + project['id']
        edit = client.patch(path + '/workflow/brief', json=dict(expected_revision=project['revision'],
            script=source['script'], style=source['style'], duration_range_seconds=[90 / 24, 100 / 24]))
        assert edit.status_code == 200, edit.text
        confirm = client.post(path + '/workflow/confirm-brief', json=dict(
            expected_revision=edit.json()['project']['revision']))
        assert confirm.status_code == 200, confirm.text
        project = confirm.json()['project']
        origin = start(client, project)
        assert origin.status_code == 202, origin.text
        operation_id = origin.json()['id']
        # A change to the live catalogue cannot alter this operation's frozen offer.
        if prefabs:
            monkeypatch.setattr(store, 'resource_producer_catalog', lambda _: [])
        operation_path = f'/api/v1/joint-plan-operations/{operation_id}/creative-step'
        workflow = app.state.joint_plan_workflow
        workflow.tick()
        if review_enabled:
            workflow.tick()
            assert reviewer.documents[0]['draft']['script']
            assert reviewer.documents[0]['draft']['narration'] is None
        for step in ('script', 'storyboard'):
            operation = store.public_operation(OWNER, operation_id)['staged']
            assert operation['awaiting_step'] == step, operation
            bound = operation['creative_steps'][-1]
            assert bound['step'] == step and bound['status'] == 'validated'
            reply = client.post(f'{operation_path}/{step}',
                json=dict(action='confirm', expected_output_sha256=bound['output_sha256']))
            assert reply.status_code == 200, reply.text
            workflow.tick()
        if review_enabled:
            workflow.tick()
            assert reviewer.documents[1]['draft']['staged_context']['recording_timeline'] is None
            assert reviewer.documents[0]['brief']['whole_film_direction']['excerpt_source'] == 'understanding'
            cut, = reviewer.documents[1]['brief']['whole_film_direction']['transitions']
            assert cut['previous']['storyboard_shot_id'] == 'hold'
            assert cut['next']['storyboard_shot_id'] == 'take'
            assert store.operation(operation_id)['editorial_review']['status'] == 'approved'
        operation = store.public_operation(OWNER, operation_id)['staged']
        script, narration, storyboard = operation['creative_steps']
        assert script['status'] == storyboard['status'] == 'confirmed'
        assert narration['status'] == 'skipped' and narration['output_sha256'] == digest(SKIPPED_NARRATION)
        assert not narration.get('job_id')
        assert [document['step'] for document in creative.inputs.values()] == ['script', 'storyboard']
        assert legacy.submits == combined.submits == 0 and technical.submits == 1
        view = client.get(path + '/joint-plan').json()
        version, = view['versions']
        version_id = version['id']
        stored = store.version(OWNER, version_id)
        candidate = stored['silent_candidate']
        if prefabs:
            node, = stored['silent_resource_definitions']['nodes']
            assert node['producer'] == 'python2d' and node['inputs']['recipe']['backend'] == 'skia'
            assert node['dependencies'] == []
            assert candidate['handoff']['resource_placements'][0]['scene_start_frame'] == 28
            assert stored['resource_planning']['status'] == 'waiting_facts'
        else:
            assert stored['silent_resource_definitions'] is None
        assert candidate['schema_version'] == CANDIDATE_SCHEMA
        assert candidate['stages'][1]['result'] == SKIPPED_NARRATION
        assert candidate['handoff']['frame_count'] == 96
        assert candidate['handoff']['shot_clock']['hold']['cues'][0]['frame'] == 4
        request = dict(expected_revision=view['project_revision'], version_id=version_id, expected_head_version_id=None)
        assert client.post(path + '/joint-plan/adopt', json=request).status_code == 409
        facts = version['fact_review']
        reply = client.post(path + f'/joint-plan/{version_id}/confirm-facts',
            json=dict(expected_revision=view['project_revision'], review_sha256=facts['review_sha256'],
                      fact_ids=[fact['id'] for fact in facts['facts']]))
        assert reply.status_code == 200, reply.text
        request['expected_revision'] = client.get(path).json()['revision']
        adopted = client.post(path + '/joint-plan/adopt', json=request)
        assert adopted.status_code == 200, adopted.text
        project = client.get(path).json()
        if prefabs:
            resource, = project['joint_plan']['resource_plan']['nodes']
            assert resource['placement'] == dict(scene_id=project['scenes'][0]['id'], start_frame=28)
            assert resource['local_timing'] == dict(fps=24, frame_count=9)
        assert all(not scene['narration'] for scene in project['scenes'])
        assert project['joint_plan']['direction'] == candidate['handoff']['direction']
        assert project['joint_plan']['whole_film_direction']['script_sha256'] == script['output_sha256']
        assert project['joint_plan']['direction']['depth'] == 'direct'
        started = client.post(path + '/production-runs',
            json=dict(expected_revision=project['revision'], joint_plan_version_id=version_id),
            headers={'Idempotency-Key': 'silent-brief-production'})
        assert started.status_code == 202, started.text
        run = started.json()
        assert run['audio_mode'] == 'silent' and run['phase'] == 'module'
        assert 'audio' not in run['workflow_stages']
