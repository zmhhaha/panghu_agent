import io
import json
import math
import shutil
import struct
import wave

import httpx
import pytest
from fastapi.testclient import TestClient

from video_workbench.app import create_app
from video_workbench.sound_learning_service import SoundLearningService
from video_workbench.speech import SpeechClient, SpeechSettings, inspect_wav


SOUND = '/api/v1/sound-learning'
STUDIES = f'{SOUND}/pause-studies'
TRIALS = f'{SOUND}/pause-trials'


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
    def study(self, source_url, targets, *, evidence_dir, deadline_at):
        (evidence_dir / 'source.wav').write_bytes(_wav())
        return {'title': 'Narration reference', 'results': {'narration': {
            'state': 'completed',
            'evidence': [{'start_seconds': 0, 'end_seconds': 2.2, 'label': 'source', 'filename': 'source.wav'}],
            'candidates': [{'title': 'Pause before an answer', 'description': 'Hold before revealing the cause.',
                            'start_seconds': 0, 'end_seconds': 2.2}],
        }}}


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
