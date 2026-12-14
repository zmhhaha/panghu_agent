"""Failure and recovery gates before opening a recording-first storyboard."""
from copy import deepcopy
from pathlib import Path
import subprocess

import pytest
from agent_service.contracts import ServiceError
from test_recording_first_api import recording_run, align, RecordingSpeech
from video_workbench import candidate_recording
from video_workbench.candidate_recording import _input, _anchors, prepare, request_action


@pytest.mark.parametrize('text,model', [('\u6cb3\u6c34', 'wenet'), ('WAV', 'sensevoice')])
def test_local_aligner_resolves_model_before_switching_worker_directory(tmp_path, monkeypatch, text, model):
    monkeypatch.chdir(tmp_path)

    def run(command, *, cwd, **kwargs):
        assert Path(cwd) == Path(candidate_recording.__file__).resolve().parents[1]
        assert Path(command[-2]) == tmp_path.resolve() / model
        raise subprocess.TimeoutExpired(command, kwargs['timeout'])

    monkeypatch.setattr(candidate_recording.subprocess, 'run', run)
    aligner = candidate_recording.local_aligner('wenet', 'sensevoice')
    with pytest.raises(ServiceError, match='candidate_alignment_timeout'):
        aligner(b'fixture', {'spoken_text': text})


def tick(run, count=2):
    for _ in range(count):
        run.workflow.tick()
    return run.recording()


def test_recording_script_restart_reserves_board_once_and_keeps_unchanged_take(tmp_path):
    with recording_run(tmp_path) as run:
        assert run.action('start').status_code == 200
        take, = tick(run)['units']
        assert run.action('revise_script', notes=['Review segment boundaries.']).status_code == 200
        for step in ('script', 'narration'):
            run.workflow.tick()
            run.confirm(step)
        revised = run.recording()
        assert revised['status'] == 'ready'
        assert revised['units'] == [take]
        assert run.action('revise_script', notes=['Another pass.']).status_code == 409
        assert run.action('rerecord', recording_unit_id=take['recording_unit_id']).status_code == 409
        assert run.action('retry_alignment', recording_unit_id=take['recording_unit_id']).status_code == 409
        assert run.action('start').status_code == 200
        assert run.recording()['status'] == 'awaiting_confirmation'
        assert run.action('confirm_timeline').status_code == 200
        run.workflow.tick()
        run.confirm('storyboard')
        run.workflow.tick()
        assert run.store.operation(run.operation_id)['status'] == 'completed'
        assert run.independent.submits == 5 and run.technical.submits == 1
        assert run.recording()['alignment_calls'] == len(run.speech.calls) == 1


def test_duration_limit_blocks_board_and_keeps_original_estimate(tmp_path):
    with recording_run(tmp_path, duration_policy=dict(mode='maximum', seconds=12)) as run:
        assert run.action('start').status_code == 200
        result = tick(run)
        assert result['status'] == 'duration_exceeded'
        assert result['total_seconds'] == 13 and result['units'][0]['estimated_seconds'] == 9
        assert run.action('confirm_timeline').status_code == 409
        assert run.action('start').status_code == 409
        assert run.action('revise_narration', notes=['Shorten the narration.']).status_code == 200
        assert run.recording()['status'] == 'writing'
        assert run.independent.submits == 2 and len(run.speech.calls) == 1


def test_voice_samples_do_not_turn_into_official_recordings(tmp_path):
    with recording_run(tmp_path) as run:
        voices = run.recording()['voices']
        assert run.action('sample', voices=voices[:1]*2).status_code == 422
        assert run.action('sample', voices=voices).status_code == 200
        result = tick(run)
        assert result['status'] == 'ready' and result['alignment_calls'] == 0
        assert result['sample_calls'] == len(run.speech.calls) == 2
        for sample in result['samples']:
            assert run.client.get(sample['audio_url']).content == run.speech.data
            assert run.action('retry_alignment', recording_unit_id=sample['recording_unit_id']).status_code == 409
        assert run.action('start', voice=voices[-1], speed=1.2).status_code == 200
        unit, = tick(run)['units']
        assert run.speech.calls[-1][1:] == (voices[-1], 1.2)
        assert len(run.speech.calls) == 3
        assert unit['status'] == 'aligned' and unit['anchors'][0]['start_seconds'] == .25
        assert all(unit['recording_unit_id'] != s['recording_unit_id'] for s in result['samples'])


def test_retry_and_rerecord_use_different_identities(tmp_path):
    calls = []

    def flaky(wav, inp):
        calls.append(wav)
        if len(calls) == 1:
            raise TimeoutError()
        return align(wav, inp)

    with recording_run(tmp_path, aligner=flaky) as run:
        before = run.recording()['sha256']
        assert run.action('start').status_code == 200
        assert run.action('start', expected_sha256=before).status_code == 200
        assert run.action('start', expected_sha256=before, speed=1.5).status_code == 409
        first = tick(run)
        unit, = first['units']
        uid = unit['recording_unit_id']
        assert first['status'] == 'alignment_required' and unit['status'] == 'manual_required'
        assert run.action('confirm_timeline').status_code == 409
        assert run.action('retry_alignment', recording_unit_id=uid).status_code == 200
        second = tick(run, 1)
        assert second['status'] == 'awaiting_confirmation'
        assert second['units'][0]['recording_version'] == unit['recording_version']
        assert len(run.speech.calls) == 1 and calls == [run.speech.data] * 2
        assert run.action('rerecord', recording_unit_id=uid).status_code == 200
        new, = tick(run)['units']
        assert new['recording_version'] != unit['recording_version']
        assert new['recording_unit_id'] != uid and new['segment_id'] == unit['segment_id']
        assert run.client.get(unit['audio_url']).status_code == 404
        assert len(run.speech.calls) == 2 and len(calls) == 3


def test_import_requires_the_same_recording(tmp_path):
    def missing(*args):
        raise ServiceError('model_unavailable', 503)

    with recording_run(tmp_path, aligner=missing) as run:
        assert run.action('start').status_code == 200
        result = tick(run)
        unit, = result['units']
        uid = unit['recording_unit_id']
        document = align(run.speech.data, _input(result, unit))
        wrong = dict(document, audio_sha256='0'*64)
        assert run.action('import_alignment', recording_unit_id=uid, alignment=wrong).status_code == 409
        assert run.recording() == result
        assert run.action('import_alignment', recording_unit_id=uid, alignment=document).status_code == 200
        assert run.recording()['status'] == 'awaiting_confirmation'
        assert run.recording()['units'][0]['manual'] is True
        assert run.action('confirm_timeline').status_code == 200
        assert len(run.speech.calls) == 1


def test_split_pauses_only_current_batch():
    speech = RecordingSpeech()
    from video_workbench.candidate_recording import initial
    state = initial(speech, None)
    text = dict(segment_id='one', narration='First. Second.', pronunciation={}, duration_seconds=10,
                recording_hint=dict(multi_shot_expected=False, unit_plan='single', reason='', break_offsets=[]))
    narration = dict(segments=[text])
    op = dict(staged=dict(recording_first=state, independent=dict(steps=dict(
        narration=dict(stage=dict(result=narration))))))
    prepare(op)
    state['units'][0].update(status='aligned', duration_seconds=10, warning=False)
    previous = deepcopy(state['units'][0])
    narration['segments'].append(dict(text, segment_id='two',
        recording_hint=dict(unit_plan='split', multi_shot_expected=True, reason='Two scenes.', break_offsets=[6])))
    prepare(op)
    assert state['status'] == 'needs_segmentation' and state['units'][0] == previous
    with pytest.raises(ServiceError):
        request_action(None, op, dict(action='start'))
    assert state['calls'] == 0


def test_pronunciation_replacement_exposes_only_original_boundaries():
    inp = dict(narration='A64B', spoken_text='AsixfourB', settings=dict(pronunciation={'64':'sixfour'}))
    doc = dict(units=[dict(spoken_start=i, spoken_end=i+1, start=i/10) for i in range(9)])
    assert _anchors(inp, doc) == [dict(start=0,end=1,start_seconds=0),
        dict(start=1,end=3,start_seconds=.1),dict(start=3,end=4,start_seconds=.8)]


@pytest.mark.parametrize('invalid', ['revoked','expired'])
def test_grants_are_scoped_and_rechecked_at_adoption_and_production(tmp_path, invalid):
    from video_workbench import candidate_recording as rec

    with recording_run(tmp_path) as run:
        assert run.action('start').status_code == 200
        old = tick(run)['units'][0]
        assert run.action('confirm_timeline').status_code == 200
        op = deepcopy(run.store.operation(run.operation_id))
        owner, pid = op['owner'], op['project_id']
        op['id'] = 'new-candidate'
        op['staged'].pop('recording_timeline')
        state = rec.initial(run.speech, None)
        op['staged']['recording_first'] = state
        prepare(op)
        with run.store.store.transaction() as db:
            rec.offer_reuse(db, dict(op, project_id='another-project'))
            target, = state['units']
            assert 'reuse_options' not in target
            rec.offer_reuse(db, op)
            assert target['status'] == 'pending' and len(target['reuse_options']) == 1
            request = dict(action='reuse', recording_unit_id=target['recording_unit_id'])
            with pytest.raises(ServiceError):
                request_action(db, op, dict(request, source_unit_id='not-authorized'))
            request_action(db, op, dict(request, source_unit_id=old['recording_unit_id']))
            assert state['calls'] == 0 and state['status'] == 'awaiting_confirmation'
            rec.confirm(db, op)
            sha, records = rec.for_adoption(db, op, owner, pid)
            assert records[0]['wav'] == run.speech.data
            if invalid == 'revoked':
                rec.revoke(db, op, request)
            else:
                db.execute('UPDATE candidate_recording_grants SET expires=0 WHERE id=?', (target['grant_id'],))
            with pytest.raises(ServiceError, match='candidate_reuse_unauthorized'):
                rec.for_adoption(db, op, owner, pid)
            with pytest.raises(ServiceError, match='candidate_reuse_unauthorized'):
                rec.require_active_timeline(db, owner, pid, sha)
