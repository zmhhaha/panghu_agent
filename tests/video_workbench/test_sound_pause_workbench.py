import io
import json
import math
import shutil
import struct
from types import SimpleNamespace
import wave

import httpx
import pytest
from fastapi.testclient import TestClient

from agent_service.contracts import ServiceError
from video_workbench.app import create_app
from video_workbench.sound_learning_service import SoundLearningService
from video_workbench.sound_pause_service import SYNTHESIS_SECONDS
from video_workbench.sound_reference_comparison_service import ReferenceComparisonService
from video_workbench.speech import SpeechClient, SpeechSettings, inspect_wav


SOUND = '/api/v1/sound-learning'
STUDIES = f'{SOUND}/pause-studies'
TRIALS = f'{SOUND}/pause-trials'
COMPARISONS = f'{SOUND}/reference-comparisons'


def _wav():
    rate = 24_000
    tone = b''.join(struct.pack('<h', round(5500 * math.sin(i * math.tau * 440 / rate)))
                    for i in range(rate))
    audio = io.BytesIO()
    with wave.open(audio, 'wb') as stream:
        stream.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
        stream.writeframes(tone + bytes(rate // 5 * 2) + tone)
    return audio.getvalue()


class _LearnedNarration:
    def __init__(self, start=0):
        self.start = start

    def study(self, source_url, targets, *, evidence_dir, deadline_at):
        (evidence_dir / 'source.wav').write_bytes(_wav())
        clip = {'start_seconds': self.start, 'end_seconds': self.start + 2.2}
        return {'title': 'Narration reference', 'results': {'narration': {
            'state': 'completed',
            'evidence': [clip | {'label': 'source', 'filename': 'source.wav'}],
            'candidates': [{'title': 'Pause before an answer', 'description': 'Hold before revealing the cause.',
                            **clip}],
        }}}


class _ReferenceDiagnostics:
    transcript_available = True

    def __init__(self):
        self.calls = []

    def transcript(self, path, *, offset_seconds, duration_seconds):
        assert path.read_bytes() == _wav()
        self.calls.append(('transcript', offset_seconds, duration_seconds))
        return '自动转写的草稿'

    def compare(self, path, speech, *, offset_seconds, duration_seconds, text):
        assert path.read_bytes() == speech == _wav()
        self.calls.append(('compare', offset_seconds, duration_seconds, text))
        raise RuntimeError('Diagnostics unavailable')


class _ReferenceSpeech:
    settings = SpeechSettings('http://speech.invalid/v1', 'test-model', voice='test-voice')
    voice_catalog = [{'id': settings.voice}]

    def __init__(self):
        self.calls = []

    def synthesize(self, text, *, voice, speed, cancel_event):
        assert voice == self.settings.voice and speed == 1.0 and not cancel_event.is_set()
        self.calls.append(text)
        return SimpleNamespace(data=_wav())


def test_workbench_reference_comparison_keeps_edited_text_and_playable_audio(tmp_path):
    speech = _ReferenceSpeech()
    sound = SoundLearningService(tmp_path / 'sounds' / 'library.db', _LearnedNarration(start=12))
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False,
                     sound_learning=sound, speech_client=speech)
    comparisons = app.state.sound_reference_comparisons
    diagnostics = comparisons.audio_diagnostics = _ReferenceDiagnostics()
    with TestClient(app, base_url='http://localhost') as client:
        assert client.get('/dev/sounds/').status_code == 200
        assert client.get(COMPARISONS).json() == {
            'comparisons': [], 'synthesis_available': True, 'transcript_available': True,
        }
        csrf = client.cookies['service_csrf'].partition('.')[2]
        headers = {'Origin': 'http://localhost', 'x-csrf-token': csrf}
        source = client.post(f'{SOUND}/sources', headers=headers, json={
            'request_id': 'learning-source-1', 'source_url': 'https://www.bilibili.com/video/BV1C7sK6HEAj/',
            'targets': ['narration'],
        })
        assert source.status_code == 202, source.text
        assert sound.advance()
        interval = dict(source_id=source.json()['id'], candidate_index=0,
                        source_start_seconds=12.75, source_end_seconds=13.25)
        transcript_url = f'{COMPARISONS}/transcript'
        assert client.post(transcript_url, json=interval).status_code == 403
        client.headers.update(headers)
        response = client.post(transcript_url, json=interval)
        assert response.status_code == 200, response.text
        draft = response.json()
        assert draft['text'] == '自动转写的草稿'
        assert draft['transcript_source'] == 'audio_asr'
        assert draft['needs_review'] is True
        assert draft['source_observation']['evidence']['start_seconds'] == 12
        assert client.post(transcript_url, json=interval | {'source_end_seconds': 15}).status_code == 422

        def read_captions(url, start, end):
            assert 'BV1C7sK6HEAj' in url and (start, end) == (12.75, 13.25)
            return '这是第一句。\n这是第二句？', 'video_subtitles'

        comparisons.subtitle_reader = SimpleNamespace(read=read_captions)
        subtitle_draft = client.post(transcript_url, json=interval).json()
        assert subtitle_draft['text'] == '这是第一句。\n这是第二句？'
        assert subtitle_draft['transcript_source'] == 'video_subtitles'
        assert diagnostics.calls == [('transcript', 0.75, 0.5)]
        revised = interval | {'text': '这是第一句。\n这是第二句话？', 'request_id': 'same-text-1',
                              'transcript_source': 'video_subtitles'}
        queued = client.post(COMPARISONS, json=revised)
        assert queued.status_code == 202, queued.text
        comparison_id = queued.json()['id']
        assert queued.json()['state'] == 'queued'
        assert client.post(COMPARISONS, json=revised).json()['id'] == comparison_id
        assert client.post(COMPARISONS, json=revised | {'text': '另一段文本'}).status_code == 409
        assert comparisons.advance()
        assert not comparisons.advance()

        path = f'{COMPARISONS}/{comparison_id}'
        record = client.get(path.replace('/v1', '', 1)).json()
        assert record['state'] == 'completed'
        assert record['text'] == revised['text']
        assert record['transcript_source'] == 'video_subtitles'
        assert record['differences'] == {'state': 'unavailable'}
        assert record['source_observation'] == draft['source_observation']
        assert speech.calls == [revised['text']]
        assert diagnostics.calls == [('transcript', 0.75, 0.5), ('compare', 0.75, 0.5, revised['text'])]
        assert client.get(COMPARISONS).json()['comparisons'] == [record]
        wav = _wav()
        playback = client.get(record['speech_url'], headers={'Range': 'bytes=0-15'})
        assert playback.status_code == 206
        assert playback.headers['Content-Range'] == f'bytes 0-15/{len(wav)}'
        assert 'no-store' in playback.headers['Cache-Control']
        assert playback.content == wav[:16]
        for read in (comparisons.get_comparison, comparisons.get_speech):
            with pytest.raises(ServiceError) as error:
                read('another-owner', comparison_id)
            assert error.value.status == 404
        assert comparisons.list_comparisons('another-owner') == []

        with sound._db(write=True) as db:
            db.execute('UPDATE sound_learning_sources SET archived_at=1 WHERE id=?', (interval['source_id'],))
        assert client.post(transcript_url, json=interval).status_code == 409
        assert client.post(COMPARISONS, json=revised | {'request_id': 'archive-blocked'}).status_code == 409
        assert client.post(COMPARISONS, json=revised).json() == record
        assert client.get(record['speech_url']).content == wav


def test_reference_comparison_restart_recovers_audio_without_resynthesis(tmp_path, monkeypatch):
    sound = SoundLearningService(tmp_path / 'sounds' / 'library.db', _LearnedNarration())
    source = sound.submit_source('owner', 'source', 'https://www.bilibili.com/video/BV1C7sK6HEAj/',
                                 ['narration'])
    assert sound.advance()
    now = 100
    speech = _ReferenceSpeech()
    service = ReferenceComparisonService(tmp_path / 'comparisons.db', sound, speech, clock=lambda: now)
    inputs = dict(source_id=source['id'], candidate_index=0, source_start_seconds=0.5,
                  source_end_seconds=1.5, text='同一句话')
    unfinished = service.submit_comparison('owner', request_id='unfinished', **inputs)['id']
    assert service._claim()['id'] == unfinished
    saved = service.submit_comparison('owner', request_id='saved', **inputs)['id']

    def interrupted(*args, **kwargs):
        raise RuntimeError('Interrupted while finishing diagnostics')

    monkeypatch.setattr(service, '_finish', interrupted)
    with pytest.raises(RuntimeError, match='Interrupted'):
        service.advance()
    now += SYNTHESIS_SECONDS + 1
    restarted = ReferenceComparisonService(service.path, sound, speech, clock=lambda: now)
    assert not restarted.advance()
    failure = restarted.get_comparison('owner', unfinished)
    assert failure['state'] == 'failed'
    assert failure['error'] == 'sound_reference_synthesis_outcome_unknown'
    recovered = restarted.get_comparison('owner', saved)
    assert recovered['state'] == 'completed'
    assert recovered['differences'] == {'state': 'unavailable'}
    assert restarted.get_speech('owner', saved) == _wav()
    assert speech.calls == [inputs['text']]


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='Pause studies require FFmpeg loudness measurements')
def test_workbench_connects_narration_to_blinded_pause_study(tmp_path):
    baseline = _wav()
    speech_requests = []

    def fake_speech_service(request):
        speech_requests.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, stream=httpx.ByteStream(baseline), headers={'Content-Type': 'audio/wav'})

    speech = SpeechClient(SpeechSettings('http://speech.invalid/v1', 'kokoro-rk3588', voice='zm_yunjian'),
                          transport=httpx.MockTransport(fake_speech_service))
    sound = SoundLearningService(tmp_path / 'sounds' / 'library.db', _LearnedNarration())
    app = create_app(db_path=tmp_path / 'workbench.db', local_mode=True, background=False,
                     sound_learning=sound, speech_client=speech)
    try:
        with TestClient(app, base_url='http://localhost') as client:
            assert client.get('/dev/sounds/').status_code == 200
            csrf = client.cookies['service_csrf'].partition('.')[2]
            client.headers.update({'Origin': 'http://localhost', 'x-csrf-token': csrf})
            source = client.post(f'{SOUND}/sources', json={
                'request_id': 'learning-source-1', 'source_url': 'https://www.bilibili.com/video/BV1C7sK6HEAj/',
                'targets': ['narration'],
            })
            assert source.status_code == 202
            source_id = source.json()['id']
            assert sound.advance()
            assert client.get(f'{STUDIES}?source_id={source_id}').json()['synthesis_available'] is True

            draft = dict(request_id='pause-study-1', source_id=source_id, candidate_index=0,
                         text='水从哪里来？水珠来自空气。', source_start_seconds=1,
                         source_end_seconds=1.65, question='水珠来自哪里？', expected_answer='空气')
            created = client.post(STUDIES, json=draft)
            assert created.status_code == 202, created.text
            study_id = created.json()['id']
            path = f'{STUDIES}/{study_id}'
            assert app.state.pause_studies.advance()
            study = client.get(path).json()
            assert study['state'] == 'needs_confirmation', study
            assert len(study['quiet_spans']) == 1
            assert client.get(study['baseline_url']).content == baseline
            assert client.post(STUDIES, json=draft).json()['id'] == study_id

            confirmation = client.post(f'{path}/confirm', json={
                'request_id': 'pause-confirm-1', 'span_id': study['quiet_spans'][0]['id'],
                'before_anchor': '哪里来', 'after_anchor': '水珠来自', 'boundary_type': 'reveal',
                'recipe_total_ms': 650,
            })
            assert confirmation.is_success, confirmation.text
            if confirmation.json()['state'] != 'ready':
                assert app.state.pause_studies.advance()
            assert client.get(path).json()['state'] == 'ready'

            invite = client.post(f'{path}/trials', json={'request_id': 'pilot-review-1', 'group': 'baseline_recipe'})
            assert invite.is_success, invite.text
            trial_id = invite.json()['id']
            page = client.get(invite.json()['review_url'])
            assert page.status_code == 200, page.text
            trial_path = f'{TRIALS}/{trial_id}'
            pair = client.get(trial_path).json()
            assert pair['question'] == draft['question']
            assert not {'variants', 'group', 'expected_answer', 'measurements', 'b_url'}.intersection(pair)
            assert client.get(f'{trial_path}/media/b').status_code == 409
            answer = client.post(f'{trial_path}/answer', json={'understanding_answer': '空气'})
            assert answer.is_success, answer.text
            pair = answer.json()
            a, b = (client.get(pair[key]).content for key in ('a_url', 'b_url'))
            assert sorted(round(inspect_wav(data).duration_seconds, 2) for data in (a, b)) == [2.2, 2.65]

            vote = client.post(f'{trial_path}/vote', json={
                'naturalness_a': 4, 'naturalness_b': 5, 'understanding_answer': '空气', 'preference': 'b',
                'artifact_a': False, 'artifact_b': False, 'comment': '',
            })
            assert vote.is_success, vote.text
            decision = client.post(f'{path}/decision', json={'decision': 'approve', 'reason': 'The pause helps.'})
            assert decision.is_success, decision.text
            generic = client.post(f'{path}/trials', json={'request_id': 'pilot-review-2', 'group': 'generic_recipe'})
            assert generic.status_code == 201, generic.text
            supplemental = f"{TRIALS}/{generic.json()['id']}"
            understanding = client.post(f'{supplemental}/answer', json={'understanding_answer': '空气'})
            assert understanding.is_success, understanding.text
            pair = understanding.json()
            a, b = (client.get(pair[key]).content for key in ('a_url', 'b_url'))
            assert sorted(round(inspect_wav(data).duration_seconds, 2) for data in (a, b)) == [2.5, 2.65]
            assert len([path for path, _ in speech_requests if path == '/v1/audio/speech']) == 1
    finally:
        speech.close()
