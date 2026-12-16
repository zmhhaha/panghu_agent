"""A new release adds real WAV measurements without granting listening or adoption."""
from copy import deepcopy
from hashlib import sha256
import io
import math
import shutil
import struct
import subprocess
import wave

import pytest

from agent_service import evaluation_skills as skills
from agent_service.contracts import ServiceError
from video_workbench import candidate_recording as recording
from video_workbench import candidate_recording_review as review
from video_workbench.audio_store import _wav
from test_recording_first_api import recording_run
from test_production_runs import wav


def _audio():
    data = io.BytesIO()
    with wave.open(data, 'wb') as source:
        source.setnchannels(1)
        source.setsampwidth(2)
        source.setframerate(16000)
        tone = b''.join(struct.pack('<h', int(10000 * math.sin(2*math.pi*440*i/16000))) for i in range(16000))
        source.writeframes(tone + b'\x00\x00' * 6400 + tone)
    return data.getvalue()


@pytest.fixture
def enabled(tmp_path, monkeypatch):
    from combined_review_fixture import repository
    repo = repository(tmp_path)
    monkeypatch.setattr(skills, 'configured_repository', lambda: repo)
    return repo


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='requires real FFmpeg')
def test_real_silence_and_loudness_are_measured_without_subjective_claims(enabled):
    data = _audio()
    state = {}
    review.freeze(state)
    unit = dict(recording_unit_id='r', recording_version='v', segment_id='s')
    inp = dict(spoken_text='reference')
    report = review.screen(state, unit, inp, data, _wav(data), timeout=10)
    result = report['result']
    assert result['mode'] == 'objective_only'
    assert result['verdict'] is result['evaluator'] is None and not result['rounds']
    assert report['baseline'] is None
    values = {row['metric']: row['value'] for row in result['objective']}
    assert values['duration'] == 2.4
    assert values['quiet_start'] == pytest.approx(1, abs=.01)
    assert values['quiet_end'] == pytest.approx(1.4, abs=.01)
    assert math.isfinite(values['integrated_loudness']) and -15 < values['true_peak'] < -5
    review.verify(state, dict(unit, narration_review=report), inp, data, _wav(data))
    for update in [dict(recording_version='old'), dict(recording_unit_id='x'), dict(segment_id='q')]:
        with pytest.raises(ServiceError, match='candidate_narration_review_changed'):
            review.verify(state, dict(unit, narration_review=report, **update), inp, data, _wav(data))
    with pytest.raises(ServiceError, match='candidate_narration_review_changed'):
        review.verify(state, dict(unit, narration_review=report), dict(spoken_text='changed'), data, _wav(data))
    report['result']['verdict'] = 'X'
    with pytest.raises(ServiceError, match='candidate_narration_review_changed'):
        review.verify(state, dict(unit, narration_review=report), inp, data, _wav(data))


def test_formal_candidate_freezes_skill_and_never_remeasures_on_realign_or_get(tmp_path, enabled, monkeypatch):
    calls = []

    def unavailable(data, duration, timeout):
        calls.append(sha256(data).hexdigest())
        raise subprocess.TimeoutExpired('ffmpeg', timeout)

    monkeypatch.setattr(review, '_measure', unavailable)
    with recording_run(tmp_path) as run:
        assert run.recording()['narration_skill']['skill_id'] == 'narration-blind-review'
        assert not run.recording()['narration_skill']['prompt_delivery_verified']
        assert 'narration_skill_binding' not in run.recording()
        # A changed host catalog cannot change a previously frozen recording.
        monkeypatch.setattr(skills, 'configured_repository', lambda: pytest.fail('read a newer release'))
        assert run.action('sample', voices=run.recording()['voices']).status_code == 200
        for _ in range(2):
            run.workflow.tick()
        assert not calls and all('narration_review' not in unit for unit in run.recording()['samples'])
        assert run.action('start').status_code == 200
        for _ in range(2):
            run.workflow.tick()
        first, = run.recording()['units']
        report = first['narration_review']
        assert report['measurement_status'] == 'measurement_timeout'
        assert report['skill_sha256'] == run.recording()['narration_skill']['sha256']
        assert report['source']['audio_sha256'] == first['audio_sha256']
        assert len(report['result']['objective']) == 1
        assert run.action('retry_alignment', recording_unit_id=first['recording_unit_id']).status_code == 200
        run.workflow.tick()
        assert run.recording()['units'][0]['narration_review'] == report
        assert run.action('rerecord', recording_unit_id=first['recording_unit_id']).status_code == 200
        assert 'narration_review' not in run.recording()['units'][0]
        assert 'prior_measurement' not in run.recording()['units'][0]
        for _ in range(2):
            run.workflow.tick()
        second, = run.recording()['units']
        current = second['narration_review']
        assert current['source']['recording_version'] != report['source']['recording_version']
        assert current['baseline'] == report['source']
        assert {row['candidate'] for row in current['result']['objective']} == {'X', 'Y'}
        assert run.action('confirm_timeline').status_code == 200
        op = run.store.operation(run.operation_id)
        with run.store.store.transaction() as db:
            recording.for_adoption(db, op, op['owner'], op['project_id'])
            bad = deepcopy(op)
            bad['staged']['recording_first']['units'][0]['narration_review']['result']['verdict'] = 'X'
            with pytest.raises(ServiceError, match='candidate_narration_review_changed'):
                recording.for_adoption(db, bad, op['owner'], op['project_id'])
            # A consented copy binds a new unit without sending the source to a reviewer again.
            copy = deepcopy(op)
            copy['id'] = 'different-candidate'
            copy['staged'].pop('recording_timeline')
            state = copy['staged']['recording_first']
            state.update(status='writing', units=[])
            recording.prepare(copy)
            recording.offer_reuse(db, copy)
            target, = state['units']
            assert 'prior_measurement' not in recording.public(state)['units'][0]['reuse_options'][0]
            recording.grant_reuse(db, copy, target, second['recording_unit_id'])
            assert target['narration_review']['measurement_status'] == 'retained'
            assert target['narration_review']['source']['recording_unit_id'] == target['recording_unit_id']
            assert target['narration_review']['baseline'] is None
            recording.confirm(db, copy)
            recording.for_adoption(db, copy, copy['owner'], copy['project_id'])
        assert len(calls) == 2 and len(run.speech.calls) == 4


def test_reused_measurement_binds_new_unit_and_rejects_pair_with_different_text(enabled):
    data = wav(1)
    info = _wav(data)
    state = {}
    review.freeze(state)
    unit = dict(recording_unit_id='old', recording_version='v1', segment_id='piece',
                audio_sha256=sha256(data).hexdigest())
    inp = dict(spoken_text='phrase')
    unit['narration_review'] = review.screen(state, unit, inp, data, info)
    prior = review.previous_take(unit)
    assert review.previous_take(dict(unit, grant_id='restricted')) is None
    reused = review.screen(state, dict(unit, recording_unit_id='new'), inp, data, info, reuse=prior)
    assert reused['measurement_status'] == 'retained'
    assert reused['result']['case_id'] == 'new' and reused['baseline'] is None
    assert reused['source']['recording_unit_id'] == 'new'
    mismatch = review.screen(state, dict(unit, recording_unit_id='changed', prior_measurement=prior),
        dict(spoken_text='different'), data, info)
    assert mismatch['baseline'] is None
    assert all(row['candidate'] == 'X' for row in mismatch['result']['objective'])


def test_original_skill_release_keeps_history_unchanged(monkeypatch):
    monkeypatch.delenv('EVALUATION_SKILLS_ROOT', raising=False)
    monkeypatch.delenv('EVALUATION_SKILLS_CATALOG_SHA256', raising=False)
    state = {}
    review.freeze(state)
    assert not state
