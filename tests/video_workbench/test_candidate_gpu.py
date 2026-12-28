"""Queue participation, device downtime and recording adoption with scene-level voices."""
from copy import deepcopy
import time

import pytest

from agent_service.contracts import ServiceError
from video_workbench import candidate_recording as rec, gpu_speech
from test_recording_adoption import adopt, current, begin, children, env
from test_recording_first_api import RecordingSpeech, recording_run


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(gpu_speech, 'configured', lambda: True)


def test_queue_disconnect_recovers_with_same_key_and_restores_deadline(tmp_path, monkeypatch):
    with recording_run(tmp_path) as run:
        state = run.recording()
        unit, = state['units']
        assert state['model'] == run.speech.settings.model
        assert state['providers'][-1]['model'] == gpu_speech.MODEL
        assert unit['spoken_length'] == len(unit['narration'])
        key = unit['segment_id']
        assert run.action('start', model=gpu_speech.MODEL, speed=1.1).status_code == 422
        assert run.action('start', model=gpu_speech.MODEL, segment_voices={'unknown':'Dylan'}).status_code == 422
        assert run.action('start', model=gpu_speech.MODEL, segment_voices={key:'Dylan'},
                          segment_instructions={key:'语气活泼'}).status_code == 200
        calls = []

        def exchange(**fields):
            calls.append(fields)
            if len(calls)==1:
                raise ServiceError('gpu_queue_unavailable',503)
            return dict(job_id='a'*32, state={2:'queued',3:'running',4:'completed'}[len(calls)], data=run.speech.data)

        monkeypatch.setattr(gpu_speech,'exchange',exchange)
        run.workflow.tick()
        waiting, = run.recording()['units']
        assert waiting['status']=='waiting_gpu' and waiting['gpu_state']=='offline'
        with run.store.store.transaction() as db:
            op = run.store._op(db,run.operation_id)
            op['deadline_at'] = time.time()-100
            run.store._write_op(db,op)
        for status in ('queued','running','completed'):
            run.workflow.tick()
            take, = run.recording()['units']
            assert take['gpu_state']==status
        assert len({c['request_id'] for c in calls}) == 1
        assert {c['seed'] for c in calls} == {42}
        assert all(c['speaker']=='Dylan' and c['instruction']=='语气活泼' for c in calls)
        assert [c['job_id'] for c in calls] == [None,None,'a'*32,'a'*32]
        assert run.store.operation(run.operation_id)['deadline_at'] > time.time()
        assert take['status']=='waiting_alignment' and run.recording()['calls']==1
        assert run.client.get(take['audio_url']).content == run.speech.data
        run.workflow.tick()
        assert run.recording()['status']=='awaiting_confirmation'
        assert run.action('confirm_timeline').status_code==200
        assert not run.speech.calls


def test_sampling_is_separate_and_failure_requires_explicit_new_take(tmp_path, monkeypatch):
    calls = []
    with recording_run(tmp_path) as run:
        def exchange(**fields):
            calls.append(fields)
            if len(calls)==3:
                return dict(job_id='b'*32, state='failed', error='gpu_error')
            return dict(job_id='c'*32, state='completed', data=run.speech.data)

        monkeypatch.setattr(gpu_speech,'exchange',exchange)
        assert run.action('sample',model=gpu_speech.MODEL,voices=['Vivian','Dylan']).status_code==200
        run.workflow.tick()
        run.workflow.tick()
        state = run.recording()
        assert state['status']=='ready' and state['model']==run.speech.settings.model
        assert state['sample_calls']==2 and state['alignment_calls']==0
        assert run.action('start',model=gpu_speech.MODEL,voice='Dylan').status_code==200
        run.workflow.tick()
        take, = run.recording()['units']
        assert take['status']=='failed' and take['gpu_error']=='gpu_error'
        assert run.action('rerecord',recording_unit_id=take['recording_unit_id']).status_code==200
        run.workflow.tick()
        run.workflow.tick()
        assert run.recording()['status']=='awaiting_confirmation'
        assert len({c['request_id'] for c in calls})==4 and calls[-1]['speaker']=='Dylan'
        assert [c['seed'] for c in calls[-2:]] == [42, 43]
        assert calls[-1]['instruction'] == calls[-2]['instruction']
        assert not run.speech.calls


def test_segment_preflight_and_changed_role_only(monkeypatch):
    state = rec.initial(RecordingSpeech(),None)
    line = dict(segment_id='one',narration='下雨了。',pronunciation={},duration_seconds=4,
                recording_hint=dict(unit_plan='single'))
    lines = [line,dict(line,segment_id='two',narration='下' * 237 + '雨。', pronunciation={'雨':'下雨天'})]
    op = dict(staged=dict(recording_first=state,independent=dict(steps=dict(
        narration=dict(stage=dict(result=dict(segments=lines)))))))
    rec.prepare(op)
    request = dict(action='start',model=gpu_speech.MODEL,voice='Vivian',segment_voices={'two':'Dylan'})
    with pytest.raises(ServiceError,match='candidate_gpu_text_too_long'):
        rec.request_action(None,op,request)
    assert state['calls']==0 and state['model']==RecordingSpeech.settings.model
    lines[1]['pronunciation']={'雨':'下雨'}
    rec.prepare(op)
    monkeypatch.setattr(gpu_speech,'configured',lambda:False)
    with pytest.raises(ServiceError,match='candidate_speech_unavailable'):
        rec.request_action(None,op,request)
    monkeypatch.setattr(gpu_speech,'configured',lambda:True)
    rec.request_action(None,op,request)
    for u in state['units']:
        u.update(status='aligned',duration_seconds=4)
    old = deepcopy(state['units'])
    state.update(status='awaiting_confirmation')
    rec.request_action(None,op,dict(request,segment_voices={'two':'Eric'}))
    first,second = state['units']
    assert first==old[0] and first['voice']=='Vivian'
    assert second['status']=='pending' and second['voice']=='Eric'
    assert second['recording_unit_id']!=old[1]['recording_unit_id']


def test_multi_voice_adoption_and_production_freeze_do_not_switch_provider(env, current):
    def cast(recordings, shots, rows):
        for take, voice in zip(recordings,['Serena','Dylan'],strict=True):
            take['audio_input']['settings'].update(model=gpu_speech.MODEL,voice=voice,
                                                   instruction='低声',speed=1.0)

    env.joint.recording_first_enabled=True
    project = adopt(env,change=cast)
    assert not any(scene['audio_stale'] for scene in project['scenes'])
    assert [s['speech_settings']['voice'] for s in project['scenes']]==['Serena','Dylan']
    run = begin(env)
    assert run['workflow_approved']==['audio']
    env.runs.tick()
    assert [op['kind'] for op in children(env,'audio_operations')]==['recording_adoption']*2
    assert len(children(env,'film_module_operations'))==1
