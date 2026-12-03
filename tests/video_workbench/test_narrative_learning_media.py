import base64
from hashlib import sha256
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError
from test_remote_reference_media import Transport
from video_workbench.narrative_learning_media import BilibiliNarrativeSource
from video_workbench.remote_reference_media import RemoteReferenceMedia


URL = 'https://www.bilibili.com/video/BV1BxWu6SESe/?p=1'
VIDEO = 'https://cdn.bilivideo.com/video.mp4'
AUDIO = 'https://cdn.bilivideo.com/audio.m4a'


@pytest.fixture(scope='module')
def source_media(tmp_path_factory):
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        pytest.skip('actual FFmpeg/FFprobe required')
    target = tmp_path_factory.mktemp('narrative-visual-fixture') / 'source.mp4'
    result = subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
        'testsrc2=size=320x180:rate=24', '-f', 'lavfi', '-i', 'anullsrc=r=16000:cl=mono',
        '-t', '10', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-movflags', '+faststart',
        '-c:a', 'aac', '-threads', '1', str(target)], capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    return target.read_bytes()


def _bilibili(adapter, monkeypatch, *, audio):
    descriptor = dict(source_url=URL, source_id='bilibili:BV1BxWu6SESe:p1', title='图像叙事',
        duration_seconds=10, width=320, height=180, source_snapshot_sha256='a' * 64)
    monkeypatch.setattr(adapter, '_bilibili', lambda url, budget, *, include_tracks: (
        descriptor, VIDEO, {}, 1, audio))
    monkeypatch.setattr(adapter, '_json', lambda url, budget: {})


@pytest.mark.parametrize('audio', [[], [dict(baseUrl=AUDIO)]])
def test_absent_or_unrecognized_audio_uses_observed_frames_throughout_original(tmp_path, monkeypatch, source_media, audio):
    transport = Transport(source_media)
    adapter = RemoteReferenceMedia(tmp_path, transport=transport)
    _bilibili(adapter, monkeypatch, audio=audio)
    calls = []

    def transcribe(wav, *, deadline_at):
        assert wav.is_file()
        calls.append(wav)
        return []

    result = BilibiliNarrativeSource(adapter, SimpleNamespace(transcribe=transcribe)).acquire('script', URL)
    shots = result['shots']
    assert len(calls) == bool(audio)
    assert result['transcript'] == [] and result['transcript_kind'] is None
    assert [shot['id'] for shot in shots] == [f'visual-{i}' for i in range(1, 6)]
    assert shots[0]['start_seconds'] == shots[0]['evidence_time'] == 0
    assert 9 <= shots[-1]['evidence_time'] < shots[-1]['end_seconds'] == result['source']['duration_seconds'] == 10
    assert all(left['end_seconds'] == right['start_seconds'] for left, right in zip(shots, shots[1:]))
    for shot in shots:
        assert shot['start_seconds'] <= shot['evidence_time'] < shot['end_seconds']
        assert shot['preview_image'].startswith('data:image/jpeg;base64,')
        raw = base64.b64decode(shot['preview_image'].split(',', 1)[1], validate=True)
        assert raw.startswith(b'\xff\xd8\xff') and sha256(raw).hexdigest() == shot['frame_sha256']
    assert len({shot['frame_sha256'] for shot in shots}) == len(shots)
    assert {url for url, _, _ in transport.calls} == ({VIDEO, AUDIO} if audio else {VIDEO})
    assert not list(tmp_path.iterdir())


def test_visual_fallback_does_not_hide_transport_failures(tmp_path, monkeypatch):
    adapter = RemoteReferenceMedia(tmp_path, transport=Transport(b''))
    _bilibili(adapter, monkeypatch, audio=[])

    def unavailable(*args):
        raise ServiceError('remote_reference_fetch_failed', 502)

    monkeypatch.setattr(adapter, '_json', unavailable)
    with pytest.raises(ServiceError, match='remote_reference_fetch_failed'):
        BilibiliNarrativeSource(adapter).acquire('script', URL)
