from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError
from video_workbench import sound_pause_service
from video_workbench.sound_pause_service import PauseStudyService, SYNTHESIS_SECONDS


class _SoundLearning:
    @staticmethod
    def get_source(owner, source_id):
        assert (owner, source_id) == ('owner', 'source')
        clip = {'start_seconds': 1, 'end_seconds': 3}
        evidence = clip | {'media_url': '/api/v1/sound-learning/sources/source/evidence/audio.wav'}
        return {'url': 'https://example.com/reference.mp4', 'title': 'Reference', 'results': {
            'narration': {'state': 'completed', 'candidates': [clip], 'evidence': [evidence]}}}

    @staticmethod
    def get_evidence(owner, source_id, filename):
        assert (owner, source_id, filename) == ('owner', 'source', 'audio.wav')
        return Path('audio.wav'), 'audio/wav'


class _Speech:
    settings = SimpleNamespace(model='test', voice='voice')

    def __init__(self):
        self.calls = []

    def synthesize(self, text, *, voice, speed):
        assert voice == 'voice' and speed == 1.0
        self.calls.append(text)
        return SimpleNamespace(data=b'baseline', sha256='wav-hash', input_sha256='input-hash')


@pytest.fixture
def study_inputs():
    return dict(request_id='study', source_id='source', candidate_index=0, text='你看见什么？我看见火车。',
                source_start_seconds=1.5, source_end_seconds=2.15, question='你看见什么？', expected_answer='火车')


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.setattr(sound_pause_service, 'inspect_pause_baseline', lambda wav: {'quiet_spans': [{'id': 'pause'}]})
    monkeypatch.setattr(sound_pause_service, 'render_pause_versions',
                        lambda wav, _span, ms: (wav + b'-generic', wav + (b'-generic' if ms == 500 else b'-recipe'), {}))
    return PauseStudyService(tmp_path / 'pause.db', _SoundLearning(), _Speech())


def _confirm(service, study_id, recipe_total_ms=650):
    return service.confirm('owner', study_id, request_id='confirm', span_id='pause',
                           before_anchor='看见什么', after_anchor='我看见火车', boundary_type='reveal',
                           recipe_total_ms=recipe_total_ms)


def _vote(service, listener, trial):
    return service.vote(listener, trial, understanding_answer='火车', naturalness_a=4, naturalness_b=5,
                        preference='b', artifact_a=False, artifact_b=False, comment='')


def test_existing_pause_study_survives_archive_and_new_study_is_rejected(service, study_inputs, monkeypatch):
    existing = service.submit_study('owner', **study_inputs)
    source = service.sound_learning.get_source('owner', study_inputs['source_id'])
    monkeypatch.setattr(service.sound_learning, 'get_source', lambda *_: source | {'archived': True})
    assert service.submit_study('owner', **study_inputs)['id'] == existing['id']
    with pytest.raises(ServiceError, match='sound_pause_source_archived'):
        service.submit_study('owner', **(study_inputs | {'request_id': 'new-study'}))
    assert service.advance()
    persisted = service.get_study('owner', existing['id'])
    assert persisted['source_observation'] == existing['source_observation']
    assert service.get_baseline('owner', existing['id']) == b'baseline'


def test_blinded_trials_freeze_order_and_require_first_answer(service, study_inputs):
    study_id = service.submit_study('owner', **study_inputs)['id']
    assert service.submit_study('owner', **study_inputs)['id'] == study_id
    assert service.advance()
    assert not service.advance()
    with pytest.raises(ServiceError, match='sound_pause_recipe_source_mismatch'):
        _confirm(service, study_id, 600)
    ready = _confirm(service, study_id)
    assert ready['state'] == 'ready'
    assert ready['recipe_total_ms'] == 650
    assert ready['synthesis'] == dict(model='test', voice='voice', speed=1.0, wav_sha256='wav-hash',
                                      input_sha256='input-hash')
    assert _confirm(service, study_id)['state'] == 'ready'
    assert service.speech_client.calls == [study_inputs['text']]
    with pytest.raises(ServiceError, match='sound_pause_study_not_found'):
        service.get_study('listener', study_id)

    first = service.create_trial('owner', study_id, request_id='primary1', group='baseline_recipe')['id']
    second = service.create_trial('owner', study_id, request_id='primary2', group='baseline_recipe')['id']
    optional = service.create_trial('owner', study_id, request_id='optional1', group='generic_recipe')['id']
    assert service.create_trial('owner', study_id, request_id='primary1', group='baseline_recipe')['id'] == first
    first_read = service.get_trial('owner', first)
    assert set(first_read) == {'id', 'state', 'question', 'a_url', 'answered'}
    initial_a = service.get_trial_media('owner', first, 'a')
    assert initial_a != service.get_trial_media('listener', second, 'a')
    with pytest.raises(ServiceError, match='sound_pause_first_answer_required'):
        service.get_trial_media('owner', first, 'b')
    with pytest.raises(ServiceError, match='sound_pause_first_answer_required'):
        _vote(service, 'owner', first)

    answered = service.answer('owner', first, understanding_answer='火车')
    assert service.get_trial('owner', first) == answered
    assert service.answer('owner', first, understanding_answer='火车') == answered
    with pytest.raises(ServiceError, match='sound_pause_first_answer_conflict'):
        service.answer('owner', first, understanding_answer='船')
    assert service.get_trial_media('owner', first, 'a') == initial_a
    assert {initial_a, service.get_trial_media('owner', first, 'b')} == {b'baseline', b'baseline-recipe'}
    with pytest.raises(ServiceError, match='sound_pause_trial_not_found'):
        service.get_trial('listener', first)
    with pytest.raises(ServiceError, match='sound_pause_group_already_assigned'):
        service.answer('owner', second, understanding_answer='火车')
    assert service.answer('owner', optional, understanding_answer='火车')['answered']

    with pytest.raises(ServiceError, match='sound_pause_primary_vote_required'):
        service.decide('owner', study_id, decision='approve', reason='It helps')
    assert _vote(service, 'owner', first)['state'] == 'voted'
    assert _vote(service, 'owner', first)['state'] == 'voted'
    decided = service.decide('owner', study_id, decision='approve', reason='It helps')
    assert decided['decision']['decision'] == 'approve'
    assert decided['decision']['primary_trial_ids'] == [first]
    assert decided['trials'][0]['vote']['repeated_listener']
    assert decided['trials'][0]['vote']['voted_at'] > 0
    assert service.get_trial('listener', second)['state'] == 'closed'
    assert _vote(service, 'owner', optional)['state'] == 'voted'
    assert service.create_trial('owner', study_id, request_id='optional2', group='generic_recipe')['state'] == 'pending'
    assert service.get_study('owner', study_id)['decision'] == decided['decision']


def test_identical_generic_audio_produces_no_optional_trial(service, study_inputs):
    study_id = service.submit_study('owner', **(study_inputs | {'source_end_seconds': 2.0}))['id']
    assert service.advance()
    result = _confirm(service, study_id, 500)
    assert result['measurements']['generic_recipe_identical'] is True
    with pytest.raises(ServiceError, match='sound_pause_comparison_identical'):
        service.create_trial('owner', study_id, request_id='optional', group='generic_recipe')
    assert service.create_trial('owner', study_id, request_id='primary', group='baseline_recipe')['state'] == 'pending'


def test_interrupted_synthesis_is_never_replayed(tmp_path, study_inputs):
    now = 100
    speech = _Speech()
    service = PauseStudyService(tmp_path / 'pause.db', _SoundLearning(), speech, clock=lambda: now)
    study_id = service.submit_study('owner', **study_inputs)['id']
    assert service._claim_synthesis()[0] == study_id
    now += SYNTHESIS_SECONDS + 1
    restarted = PauseStudyService(service.path, _SoundLearning(), speech, clock=lambda: now)
    assert not restarted.advance()
    study = restarted.submit_study('owner', **study_inputs)
    assert study['id'] == study_id
    assert study['state'] == 'failed'
    assert study['error'] == 'sound_pause_synthesis_outcome_unknown'
    assert speech.calls == []
