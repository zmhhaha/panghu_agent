"""Recorded segment revision exercises the real HTTP and staged workflow."""
from copy import deepcopy

from agent_service.contracts import digest
from agent_service.profiles.video_joint_plan_staged_contract import make_creative_step_result
from test_joint_plan_api import adopt, start
from test_recording_first_api import recording_run


def test_recording_first_revision_reuses_audio_and_freezes_required_events(tmp_path):
    with recording_run(tmp_path, recording_first=True) as run:
        assert run.action('start').status_code == 200
        run.workflow.tick()
        run.workflow.tick()
        assert run.action('confirm_timeline').status_code == 200
        run.workflow.tick()
        run.confirm('storyboard')
        run.workflow.tick()
        parent = run.store.operation(run.operation_id)
        assert parent['status'] == 'completed', parent['error']
        old_timeline = deepcopy(parent['staged']['recording_timeline'])
        old_board = parent['staged']['creative_result']['stages'][2]['result']
        cue = deepcopy(old_board['shots'][0]['cue'])

        original_collect = run.independent.collect
        def collect(job_id, input_sha256, document):
            if document.get('feedback', {}).get('restructure_segment'):
                assert digest(document) == input_sha256
                output = deepcopy(document['feedback']['previous_result'])
                first = output['shots'][0]
                second = deepcopy(first)
                first['end_seconds'] = 4
                second.update(shot_id='shot-2', start_seconds=4)
                anchor = document['creative_input']['recording_timeline']['segments'][0]['anchors'][4]
                text = document['prior'][1]['result']['segments'][0]['narration']
                second['cue'] = dict(id='cue-2', start=anchor['start'], end=anchor['end'],
                    excerpt=text[anchor['start']:anchor['end']], at_seconds=anchor['start_seconds'])
                output['shots'].append(second)
                second_direction = deepcopy(output['direction']['shots'][0])
                second_direction['shot_id'] = 'shot-2'
                output['direction']['shots'].append(second_direction)
                return make_creative_step_result(document, output)
            return original_collect(job_id, input_sha256, document)
        run.independent.collect = collect
        original_technical = run.technical.collect
        def technical(job_id, input_sha256, document):
            result = original_technical(job_id, input_sha256, document)
            if document.get('technical_revision_source', {}).get('mode') == 'segment-restructure.v1':
                result['scene_groups'][0]['shot_ids'] = [s['shot_id'] for s in result['shot_selections']]
                result['scene_groups'] = result['scene_groups'][:1]
            return result
        run.technical.collect = technical
        project = run.client.get(f'/api/projects/{run.project["id"]}').json()
        response = start(run.client, project, key='segment-restructure',
            refinement=dict(version_id=parent['version_id'], notes=['Refine the pause.']),
            staged_revision=dict(restart_step='storyboard', segment_id='task', restructure_segment=True))
        assert response.status_code == 202, response.text
        child_id = response.json()['id']
        run.workflow.tick()
        child = run.store.operation(child_id)
        assert child['staged']['recording_timeline'] == old_timeline
        assert child['staged']['binding']['segment_revision']['required_events'][0]['cue'] == cue
        assert child['staged']['independent']['awaiting_step'] == 'storyboard', child['error']
        state = run.store.public_operation('local-developer', child_id)['staged']
        response = run.client.post(f'/api/v1/joint-plan-operations/{child_id}/creative-step/storyboard',
            json=dict(action='confirm', expected_output_sha256=state['creative_steps'][-1]['output_sha256']))
        assert response.status_code == 200, response.text
        run.workflow.tick()
        child = run.store.operation(child_id)
        assert child['status'] == 'completed', child['error']
        assert len(child['staged']['creative_result']['stages'][2]['result']['shots']) == 2
        assert len(run.speech.calls) == 1
        assert run.store.operation(run.operation_id) == parent
        path = f'/api/v1/projects/{run.project["id"]}/joint-plan'
        candidate = next(v for v in run.client.get(path).json()['versions'] if v['id'] == child['version_id'])
        project = run.client.get(f'/api/projects/{run.project["id"]}').json()
        facts = candidate['fact_review']
        checked = run.client.post(f'{path}/{candidate["id"]}/confirm-facts', json=dict(
            expected_revision=project['revision'], review_sha256=facts['review_sha256'],
            fact_ids=[row['id'] for row in facts['facts']]))
        assert checked.status_code == 200, checked.text
        adopted = adopt(run.client, run.app, run.project, candidate)
        assert adopted.status_code == 200, adopted.text
        project = adopted.json()
        revision = project['joint_plan']['segment_revision']
        assert revision['required_events'][0]['cue'] == cue
        from video_workbench.segment_storyboard_revision import event_instruction
        production = dict(frozen={'joint_plan': project['joint_plan']},
                          items=[{'scene_id': project['scenes'][0]['id']}])
        assert cue['excerpt'] in event_instruction(production, 0)
        from test_shot_author_guidance import run_fixture
        from video_workbench.production_run_store import ProductionRunStore
        request_run = run_fixture()
        request_run['frozen'] = production['frozen']
        request_run['items'][0]['scene_id'] = project['scenes'][0]['id']
        request = ProductionRunStore._film_module_request(request_run, 0, 1)
        assert cue['excerpt'] in request['instruction']
