import base64
from hashlib import sha256
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from agent_service.contracts import ServiceError
from test_remote_reference_media import Transport
from video_workbench.narrative_learning_media import BilibiliNarrativeSource, _cut_peaks, _limit_cut_peaks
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


def test_storyboard_motion_preserves_absolute_pts_and_checks_snapshot(tmp_path, monkeypatch, source_media):
    adapter = RemoteReferenceMedia(tmp_path, transport=Transport(source_media))
    _bilibili(adapter, monkeypatch, audio=[])
    source = dict(url=URL, source_snapshot_sha256='a'*64, duration_seconds=10)
    provider = BilibiliNarrativeSource(adapter)
    frames = provider.motion_window(source, 2.25, 4.25)
    assert [t for t, _ in frames] == pytest.approx([2.25 + n/24 for n in range(48)])
    assert all(raw.startswith(b'\xff\xd8') for _, raw in frames)
    assert not list(tmp_path.glob('storyboard-motion-*'))
    source['source_snapshot_sha256'] = 'b'*64
    with pytest.raises(ServiceError, match='remote_reference_source_changed'):
        provider.motion_window(source, 2.25, 4.25)
    with pytest.raises(ServiceError, match='excerpt_invalid'):
        provider.motion_window(source, 1, 9)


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


def test_storyboard_merges_adjacent_transition_peaks_and_keeps_opening_frame():
    peaks = [(0, 0, 'opening'), (1.0, .31, 'first'), (1.067, .37, 'peak'),
             (1.100, .21, 'tail'), (1.29, .23, 'weak'), (2.0, .5, 'strong')]
    assert _cut_peaks(peaks) == [peaks[index] for index in (0, 2, 4, 5)]


def test_weak_transitions_fill_unused_capacity_without_replacing_strong_cuts(monkeypatch):
    monkeypatch.setattr('video_workbench.narrative_learning_media.MAX_SHOTS', 4)
    peaks = [(0, 0, 'opening'), (1.0, .22, 'weakest'), (2.0, .32, 'strong'),
             (3.0, .24, 'weak'), (4.0, .26, 'strongest-weak')]
    assert _limit_cut_peaks(peaks) == [peaks[index] for index in (0, 2, 3, 4)]
    dense = [peaks[0], *[(moment, .4, str(moment)) for moment in range(1, 5)]]
    with pytest.raises(ServiceError, match='narrative_shot_limit'):
        _limit_cut_peaks(dense)


@pytest.mark.parametrize('weak_cut', [False, True])
def test_storyboard_keeps_cut_evidence_distinct_from_full_source_samples(tmp_path, monkeypatch, source_media, weak_cut):
    if weak_cut:
        video = tmp_path / 'weak-cut.mp4'
        ffmpeg = ['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                  "nullsrc=size=320x180:rate=24:duration=10,geq=lum='if(lt(T,4),64,86)':cb=128:cr=128",
                  '-c:v', 'libx264', '-qp', '0', '-pix_fmt', 'yuv420p', '-movflags', '+faststart',
                  '-threads', '1', str(video)]
        subprocess.run(ffmpeg, capture_output=True, timeout=20, check=True)
        source_media = video.read_bytes()
    adapter = RemoteReferenceMedia(tmp_path / 'acquired', transport=Transport(source_media))
    _bilibili(adapter, monkeypatch, audio=[])
    scans = []
    run = adapter._run

    def track(command, *args):
        if '-filter_complex' in command:
            scans.append(command)
        return run(command, *args)

    monkeypatch.setattr(adapter, '_run', track)
    result = BilibiliNarrativeSource(adapter).acquire('storyboard', URL)
    assert len(scans) == 1
    shots = result['shots']
    assert len(shots) == 1 + weak_cut
    assert shots[0]['start_seconds'] == 0 and 'cut_score' not in shots[0]
    if weak_cut:
        assert shots[0]['end_seconds'] == shots[1]['evidence_time'] == 4
        assert .20 < shots[1]['cut_score'] < .30 and shots[1]['cut_confidence'] == 'weak'
    assert shots[-1]['end_seconds'] == result['source']['duration_seconds'] == 10
    samples = result['visual_samples']
    assert [sample['id'] for sample in samples] == [f'sample-{index}' for index in range(1, 6)]
    assert samples[0]['start_seconds'] == samples[0]['evidence_time'] == 0
    assert 9 <= samples[-1]['evidence_time'] < samples[-1]['end_seconds'] == 10
    for left, right in zip(samples, samples[1:]):
        assert left['end_seconds'] == right['start_seconds']
    for sample in samples:
        assert 'cut_score' not in sample
        raw = base64.b64decode(sample['preview_image'].split(',', 1)[1], validate=True)
        assert raw.startswith(b'\xff\xd8\xff') and sha256(raw).hexdigest() == sample['frame_sha256']
