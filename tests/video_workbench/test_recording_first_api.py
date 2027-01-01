"""Run a manual recording-first candidate through adoption via the local HTTP API."""
from contextlib import contextmanager
from hashlib import sha256
from math import ceil
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_joint_plan_staged import creative_step_task, technical_task
from agent_service.profiles.video_joint_plan_staged_contract import creative_step_input, make_creative_step_result
from video_workbench import whole_film_direction
from test_joint_plan_api import Gateway, adopt, start
from test_production_runs import wav
from test_staged_joint_plan_api import StagedGateway, creative_result, direct_track
from test_staged_joint_plan_independent_api import IndependentGateway
from video_workbench.app import create_app
from video_workbench.joint_plan_store import JointPlanStore
from video_workbench.staged_narration_cues import staged_recording_alignment_beats
from video_workbench.word_alignment import build_word_alignment


class RecordingSpeech:
    settings = SimpleNamespace(model='kokoro-rk3588', voice='zm_yunjian', voice_discovery=False)
    voice_catalog = [dict(id='zm_yunjian', name='First'), dict(id='zf_xiaobei', name='Second')]

    def __init__(self):
        self.calls = []
        self.data = wav(13)

    def synthesize(self, text, *, voice, speed):
        self.calls.append((text, voice, speed))
        return SimpleNamespace(data=self.data)


def align(wav_bytes, audio_input):
    words = audio_input['spoken_text'].split()
    items = [dict(text=word, start_time=index + 0.25, end_time=index + 1)
             for index, word in enumerate(words)]
    return build_word_alignment(staged_recording_alignment_beats(audio_input), sha256(wav_bytes).hexdigest(),
        13, items, dict(kind='forced_alignment', provider='fixture', model='fixture', version='1'))


class RecordingGateway(IndependentGateway):
    def collect(self, job_id, input_sha256, request):
        task = creative_step_task(request, input_sha256)
        assert task['timing_source'] == 'confirmed_recording_v1'
        source = request['creative_input']
        step = request['step']
        # Use the shared queue fixture for the model's prose, not its estimated clock.
        fixture = dict(schema_version=source['schema_version'], planning_input=source['planning_input'],
                       binding=dict(instruction_revision=task['instruction_revision']))
        output = next(row['result'] for row in creative_result(fixture)['stages'] if row['step'] == step)
        if step == 'narration':
            output['segments'][0]['recording_hint'] = dict(multi_shot_expected=False, unit_plan='single',
                                                            reason='', break_offsets=[])
        if step == 'storyboard':
            output['direction'] = direct_track(output['shots'])
            clock, = source['recording_timeline']['segments']
            shot, = output['shots']
            shot['end_seconds'] = clock['duration_seconds']
            word = clock['anchors'][1]
            text = request['prior'][1]['result']['segments'][0]['narration']
            shot['cue'].update(start=word['start'], end=word['end'], excerpt=text[word['start']:word['end']],
                               at_seconds=word['start_seconds'])
        else:
            assert 'recording_timeline' not in source
        return make_creative_step_result(request, output)


class RecordingRun(SimpleNamespace):
    def staged(self):
        return self.store.public_operation('local-developer', self.operation_id)['staged']

    def recording(self):
        return self.staged()['recording_first']

    def action(self, action, **fields):
        fields.setdefault('expected_sha256', self.recording()['sha256'])
        return self.client.post(self.path + '/recording-first', json=dict(action=action, **fields))

    def confirm(self, step):
        state = self.staged()
        assert state.get('awaiting_step') == step, self.store.operation(self.operation_id)['error']
        checksum = state['creative_steps'][-1]['output_sha256']
        response = self.client.post(f'{self.path}/creative-step/{step}',
            json=dict(action='confirm', expected_output_sha256=checksum))
        assert response.status_code == 200, response.text


@contextmanager
def recording_run(tmp_path, speech=None, aligner=None, *, editorial_gateway=None, **start_fields):
    independent = RecordingGateway('creative')
    technical = StagedGateway('technical')
    speech = speech or RecordingSpeech()
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False,
        motion_enabled=True, joint_plan_enabled=True, joint_plan_gateway=Gateway(), staged_joint_plan_enabled=True,
        staged_creative_gateway=StagedGateway('creative'), staged_technical_gateway=technical,
        staged_independent_enabled=True, staged_independent_gateway=independent, trusted_hosts={'testserver'},
        joint_plan_editorial_enabled=editorial_gateway is not None, joint_plan_editorial_gateway=editorial_gateway,
        recording_first_enabled=True, recording_aligner=aligner or align, speech_client=speech)
    workflow = app.state.joint_plan_workflow
    with TestClient(app, base_url='https://testserver', headers={'Origin': 'https://testserver'}) as client:
        client.headers['X-CSRF-Token'] = client.get('/api/session').json()['csrf_token']
        draft = client.post('/api/projects', json=dict(title='Task queue', workflow_mode='manual',
            production_mode='motion', script='A task enters the queue. A worker accepts it.')).json()
        confirmation = client.post(f'/api/projects/{draft["id"]}/workflow/confirm-brief',
            json=dict(expected_revision=draft['revision']))
        assert confirmation.status_code == 200, confirmation.text
        project = confirmation.json()['project']
        started = start(client, project, **start_fields)
        assert started.status_code == 202, started.text
        operation_id = started.json()['id']
        run = RecordingRun(client=client, app=app, workflow=workflow, store=workflow.store, project=project,
            independent=independent, technical=technical, speech=speech, operation_id=operation_id,
            path=f'/api/v1/joint-plan-operations/{operation_id}')
        for step in ('script', 'narration'):
            workflow.tick()
            if editorial_gateway is not None and step == 'narration':
                break
            run.confirm(step)
        yield run


def test_enabled_recording_first_is_mandatory_and_cannot_bypass_confirmation(tmp_path):
    with recording_run(tmp_path) as run:
        assert run.client.get('/api/session').json()['recording_first_enabled']
        assert run.recording()['status'] == 'ready'
        fields = dict(title='Another queue', production_mode='motion', script='Jobs arrive.')
        automatic = run.client.post('/api/projects', json=dict(fields, workflow_mode='automatic'))
        assert automatic.status_code == 409 and 'production_workflow_manual_required' in automatic.text
        draft = run.client.post('/api/projects', json=fields).json()
        assert draft['workflow_mode'] == 'manual'
        assert start(run.client, draft, key='before-brief').status_code == 409
        confirmed = run.client.post('/api/projects/' + draft['id'] + '/workflow/confirm-brief',
            json=dict(expected_revision=draft['revision'])).json()['project']
        old = start(run.client, confirmed, key='old-mode-disabled', recording_first=False)
        assert old.status_code == 409 and 'candidate_recording_required' in old.text
        assert run.independent.submits == 2 and not run.speech.calls


def test_recording_first_reuses_the_confirmed_wav_and_clock_on_adoption(tmp_path):
    with recording_run(tmp_path, recording_first=True) as run:
        assert run.recording()['status'] == 'ready'
        assert run.independent.submits == 2 and run.technical.submits == 0
        assert not run.speech.calls
        response = run.action('start')
        assert response.status_code == 200, response.text
        run.workflow.tick()
        assert run.recording()['units'][0]['status'] == 'waiting_alignment'
        run.workflow.tick()
        state = run.recording()
        assert state['status'] == 'awaiting_confirmation', state
        unit, = state['units']
        assert unit['estimated_seconds'] == 9 and unit['duration_seconds'] == 13 and unit['warning']
        assert unit['audio_sha256'] == sha256(run.speech.data).hexdigest()
        preview = run.client.get(unit['audio_url'])
        assert preview.status_code == 200 and preview.content == run.speech.data
        run.workflow.tick()
        assert run.independent.submits == 2 and run.technical.submits == 0
        confirmed = run.action('confirm_timeline')
        assert confirmed.status_code == 200, confirmed.text
        run.workflow.tick()
        run.confirm('storyboard')
        run.workflow.tick()
        op = run.store.operation(run.operation_id)
        assert op['status'] == 'completed', op['error']
        script, narration, board = run.independent.inputs.values()
        assert board['prior'][0] == narration['prior'][0]
        assert script['creative_input'] == narration['creative_input']
        timeline = board['creative_input']['recording_timeline']
        assert timeline['segments'][0]['recording_sha256'] == unit['audio_sha256']
        technical, = run.technical.inputs.values()
        instructions = script['creative_input']['binding']['whole_film_direction']
        assert instructions == whole_film_direction.guidance(silent=False)
        assert run.staged()['whole_film_direction'] == dict(schema=whole_film_direction.SCHEMA)
        for step, request in zip(('script', 'narration', 'storyboard', 'technical'),
                                 (script, narration, board, technical), strict=True):
            view = creative_step_input(request['creative_input'], step)
            assert view['binding']['whole_film_direction'][step] == instructions[step]
            assert whole_film_direction.POINTER in view['planning_input']['instruction']
        assert technical_task(technical, digest(technical))['timing_source'] == 'confirmed_recording_v1'
        assert technical['creative_input']['recording_timeline'] == timeline
        shot, = technical['creative_result']['stages'][-1]['result']['shots']
        assert shot['end_seconds'] == 13 and shot['cue']['at_seconds'] == 1.25
        path = f'/api/v1/projects/{run.project["id"]}/joint-plan'
        candidate, = run.client.get(path).json()['versions']
        assert candidate['result']['scenes'][0]['duration_seconds'] == 13
        current = run.client.get(f'/api/projects/{run.project["id"]}').json()
        assert not current['scenes']
        facts = candidate['fact_review']
        checked = run.client.post(f'{path}/{candidate["id"]}/confirm-facts', json=dict(
            expected_revision=current['revision'], review_sha256=facts['review_sha256'],
            fact_ids=[row['id'] for row in facts['facts']]))
        assert checked.status_code == 200, checked.text
        adopted = adopt(run.client, run.app, run.project, candidate)
        assert adopted.status_code == 200, adopted.text
        project = adopted.json()
        assert project['joint_plan']['recording_first']
        assert project['joint_plan']['direction'] == candidate['direction']
        narrative = whole_film_direction.checked_plan(project['joint_plan'])
        assert narrative == candidate['whole_film_direction']
        validated = board['prior'][0]['result']
        assert narrative['script_sha256'] == digest(validated)
        assert narrative['continuity'] == validated['continuity']
        assert narrative['segments'] == [{k: s[k] for k in ('segment_id', 'title', 'understanding')}
                                         for s in validated['segments']]
        from video_workbench.production_film_context import freeze_production_inputs
        frozen = freeze_production_inputs(run.store.store, project, film_aware=True)
        assert frozen['joint_plan']['whole_film_direction'] == narrative
        assert candidate['direction']['depth'] == 'direct'
        scene, = project['scenes']
        assert scene['head_audio_version_id']
        audio = run.client.get(f'/api/audio-versions/{scene["head_audio_version_id"]}/audio')
        assert audio.status_code == 200 and audio.content == preview.content
        assert len(run.speech.calls) == 1
        # Preview admission must reconstruct the same recorded creative input.
        production = run.app.state.production_run_store
        preview_run = dict(owner=op['owner'], project_id=project['id'], joint_plan_version_id=candidate['id'],
            frozen=dict(joint_plan=project['joint_plan']), rendering_route=dict(scenes=[dict(scene_id=scene['id'])]))
        with production.store.transaction() as db:
            production._freeze_staged_preview_review(db, preview_run)
        assert preview_run['staged_review']['outstanding'][0]['shot_id'] == shot['shot_id']


@pytest.mark.parametrize('policy,hold', [('target', 4), ('maximum', 0)])
def test_recorded_tail_requires_reconfirmation_before_adoption(tmp_path, policy, hold):
    with recording_run(tmp_path, duration_policy=dict(mode=policy, seconds=13)) as run:
        assert run.action('start').status_code == 200
        run.workflow.tick()
        run.workflow.tick()
        assert run.action('confirm_timeline').status_code == 200
        run.workflow.tick()
        run.confirm('storyboard')
        run.workflow.tick()
        path = f'/api/v1/projects/{run.project["id"]}/joint-plan'
        version, = run.client.get(path).json()['versions']
        facts = version['fact_review']
        revision = run.client.get(f'/api/projects/{run.project["id"]}').json()['revision']
        checked = run.client.post(f'{path}/{version["id"]}/confirm-facts', json=dict(
            expected_revision=revision, review_sha256=facts['review_sha256'],
            fact_ids=[row['id'] for row in facts['facts']]))
        assert checked.status_code == 200, checked.text
        before = run.recording()
        unit, = before['units']
        segment = unit['segment_id']
        revision = run.client.get(f'/api/projects/{run.project["id"]}').json()['revision']
        body = dict(version_id=version['id'], expected_revision=revision, expected_head_version_id=None)

        def apply(tails, **changes):
            return run.client.post(path + '/adopt', json=dict(body, trailing_seconds_by_segment=tails, **changes))

        for invalid in ({'unknown': 4}, {segment: -1}, {segment: 10.1}, {segment: True}, {segment: '4'}):
            assert apply(invalid).status_code == 422
        assert apply({segment: 4}, version_id='missing').status_code == 404
        if policy == 'maximum':
            blocked = apply({segment: .001})
            assert blocked.status_code == 409 and 'joint_plan_trailing_duration_exceeded' in blocked.text
        assert not run.client.get(f'/api/projects/{run.project["id"]}').json()['scenes']
        accepted = apply({segment: hold})
        if hold:
            assert accepted.status_code == 409 and 'production_timeline_reconfirmation_required' in accepted.text
            assert run.recording() == before and len(run.speech.calls) == 1
            assert not run.client.get(f'/api/projects/{run.project["id"]}').json()['scenes']
            return
        assert accepted.status_code == 200, accepted.text
        project = accepted.json()
        scene, = project['scenes']
        receipt = project['joint_plan']['recording_adoption']
        row, = receipt['recordings']
        assert row['trailing_seconds'] == scene['trailing_seconds'] == hold
        assert row['audio_seconds'] == scene['duration_seconds'] == 13
        assert row['unit_id'] == unit['recording_unit_id']
        assert row['audio_sha256'] == unit['audio_sha256']
        assert row['alignment_sha256'] == unit['alignment_sha256']
        assert receipt['timeline_sha256'] == before['timeline_sha256']
        assert receipt['sha256'] == digest({k: v for k, v in receipt.items() if k != 'sha256'})
        assert run.recording() == before and len(run.speech.calls) == 1
        repeat = apply({segment: 3}, expected_revision=project['revision'], expected_head_version_id=version['id'])
        assert repeat.status_code == 409 and 'joint_plan_trailing_unavailable' in repeat.text


def test_recording_tail_respects_the_per_scene_and_rounded_film_clock():
    staged = dict(binding=dict(duration_range_seconds=[0, 60]), recording_first=dict(duration_policy=None))
    def row(key, seconds):
        return dict(segment_id=key, alignment=dict(audio_seconds=seconds), leading_seconds=0, trailing_seconds=0)

    apply = JointPlanStore._apply_recording_tails
    apply(staged, [row('question', 56)], {'question': 4})
    # Each 28.001 second track consumes 673 frames. The extra 3.99 seconds
    # still fit in 60 raw seconds but cannot fit in a 1440-frame delivery.
    with pytest.raises(ServiceError, match='joint_plan_trailing_duration_exceeded'):
        apply(staged, [row('question', 28.001), row('answer', 28.001)], {'question': 3.99})
    staged['binding'].clear()
    with pytest.raises(ServiceError, match='joint_plan_trailing_duration_exceeded'):
        apply(staged, [row('question', 56.01)], {'question': 4})


def test_confirmed_holds_are_part_of_the_storyboard_clock(tmp_path):
    with recording_run(tmp_path) as run:
        assert run.action('start').status_code == 200
        run.workflow.tick()
        run.workflow.tick()
        assert run.recording()['status'] == 'awaiting_confirmation'
        unit, = run.recording()['units']
        hold = dict(segment_id=unit['segment_id'], event_id='guess',
            position='after', seconds=4)
        confirmed = run.action('confirm_timeline', holds=[hold, dict(hold)])
        assert confirmed.status_code == 200, confirmed.text
        timeline = run.store.operation(run.operation_id)['staged']['recording_timeline']
        clock = timeline['production_timeline']
        row = next(row for row in clock['segments'] if row['segment_id'] == unit['segment_id'])
        assert row['holds'] == [dict(event_id='guess', position='after', seconds=4)]
        assert row['frame_count'] == ceil((unit['duration_seconds'] + 4) * 24)
        recording_row = next(row for row in timeline['segments']
            if row['segment_id'] == unit['segment_id'])
        assert recording_row['holds'] == row['holds']
        assert recording_row['frame_count'] == row['frame_count']
        assert recording_row['end_frame'] == row['end_frame']
        run.workflow.tick()
        board = next(value for value in run.independent.inputs.values()
            if value.get('step') == 'storyboard')
        assert board['creative_input']['recording_timeline'] == timeline


def test_confirmed_hold_cannot_break_the_hard_duration_limit(tmp_path):
    with recording_run(tmp_path, duration_policy=dict(mode='maximum', seconds=13)) as run:
        assert run.action('start').status_code == 200
        run.workflow.tick()
        run.workflow.tick()
        unit, = run.recording()['units']
        hold = dict(segment_id=unit['segment_id'], event_id='guess',
            position='after', seconds=1)
        blocked = run.action('confirm_timeline', holds=[hold])
        assert blocked.status_code == 422
        assert 'production_timeline_duration_exceeded' in blocked.text
        assert run.recording()['status'] == 'awaiting_confirmation'
        assert 'recording_timeline' not in run.store.operation(run.operation_id)['staged']
