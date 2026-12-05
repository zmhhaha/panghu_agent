"""Sound learning collects measured and playable source evidence through FFmpeg."""
from hashlib import sha256
import json
import shutil
import subprocess
from types import SimpleNamespace
import wave

import pytest

from agent_service.contracts import ServiceError
from test_remote_reference_media import Transport
from video_workbench.narrative_learning_media import BilibiliNarrativeSource
from video_workbench.remote_reference_media import RemoteReferenceMedia
from video_workbench.sound_learning_media import SoundLearningMedia, _windows


BILI = 'https://www.bilibili.com/video/BV1BxWu6SESe/?p=1'
VIDEO = 'https://cdn.bilivideo.com/video.mp4'
AUDIO = 'https://cdn.bilivideo.com/audio.m4a'
DIRECT = 'https://example.org/video.mp4'


def _run(*arguments):
    result = subprocess.run([*arguments], capture_output=True, check=False, timeout=30)
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    return result.stdout


@pytest.fixture(scope='module')
def media_files(tmp_path_factory):
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        pytest.skip('actual FFmpeg and FFprobe required')
    folder = tmp_path_factory.mktemp('sound-evidence-media')
    audio, video, combined, silent_video = (folder / name for name in
                                            ('audio.m4a', 'video.mp4', 'combined.mp4', 'silent.mp4'))
    _run('ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
         r"aevalsrc=if(lt(t\,1)\,0\,0.3*sin(2*PI*440*t))|0.15*sin(2*PI*660*t)*gte(t\,1):s=24000:d=14",
         '-c:a', 'aac', '-movflags', '+faststart', str(audio))
    _run('ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=size=160x90:rate=24:duration=14',
         '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-movflags', '+faststart', '-an', '-threads', '1', str(video))
    _run('ffmpeg', '-v', 'error', '-i', str(video), '-i', str(audio), '-map', '0:v', '-map', '1:a',
         '-c', 'copy', '-movflags', '+faststart', str(combined))
    shutil.copyfile(video, silent_video)
    return {AUDIO: audio.read_bytes(), VIDEO: video.read_bytes(), DIRECT: combined.read_bytes(),
            'https://example.org/no-audio.mp4': silent_video.read_bytes()}


class RangeTransport(Transport):
    def __init__(self, files):
        super().__init__(b'')
        self.files = files

    def open(self, url, *, budget, method='GET', headers=None):
        self.media = self.files[url]
        return super().open(url, budget=budget, method=method, headers=headers)


def _collector(tmp_path, monkeypatch, media_files, recognizer=None, *, duration=14):
    media = RemoteReferenceMedia(tmp_path / 'remote', transport=RangeTransport(media_files))
    descriptor = dict(source_url=BILI, source_id='bilibili:BV1BxWu6SESe:p1', title='Source audio',
                      duration_seconds=duration, width=160, height=90, source_snapshot_sha256='a' * 64)
    monkeypatch.setattr(media, '_bilibili', lambda url, budget, *, include_tracks: (
        descriptor, VIDEO, {}, 1, [{'baseUrl': AUDIO}]))
    monkeypatch.setattr(media, '_json', lambda url, budget: {})
    return SoundLearningMedia(BilibiliNarrativeSource(media, recognizer))


def _streams(path):
    return json.loads(_run('ffprobe', '-v', 'error', '-show_entries', 'stream=codec_type,channels,duration',
                           '-of', 'json', str(path)))['streams']


def test_selected_window_lengths_and_legacy_short_splits():
    assert _windows(14) == [(0, 7), (7, 14)]
    assert _windows(14, 60) == [(0, 14)]
    assert _windows(61, 45) == [(0, 45)]
    assert _windows(100, 45) == [(0, 45), (55, 100)]
    assert _windows(300, 60) == [(0, 60), (80, 140), (160, 220), (240, 300)]


@pytest.mark.parametrize('sample_seconds', [11, 61, 60.0, True])
def test_collect_rejects_invalid_window_lengths(sample_seconds, tmp_path, monkeypatch):
    collector = _collector(tmp_path, monkeypatch, {})
    with pytest.raises(ServiceError, match='sound_learning_sample_seconds_invalid'):
        collector.collect(BILI, ('narration',), evidence_dir=tmp_path / 'evidence', sample_seconds=sample_seconds)


def test_minute_evidence_stays_continuous_and_transcribable(tmp_path, monkeypatch, media_files):
    audio = tmp_path / 'long.m4a'
    _run('ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=8000:duration=62',
         '-c:a', 'aac', '-movflags', '+faststart', str(audio))

    def transcribe(path, *, deadline_at):
        with wave.open(str(path), 'rb') as source:
            assert source.getnchannels() == 1
            assert source.getframerate() == 16000
            assert source.getnframes() == 60 * 16000
        return [{'start_seconds': 58, 'end_seconds': 59, 'text': 'Near the end', 'needs_review': True}]

    recognizer = SimpleNamespace(transcribe=transcribe)
    collector = _collector(tmp_path, monkeypatch, {**media_files, AUDIO: audio.read_bytes()}, recognizer, duration=63)
    output = tmp_path / 'evidence'
    result = collector.collect(BILI, ('narration',), evidence_dir=output, sample_seconds=60)
    window, = result['windows']
    assert (window['start_seconds'], window['end_seconds']) == (0, 60)
    assert window['speech_status'] == 'observed'
    assert window['speech'][0]['end_seconds'] == 59
    assert float(_streams(output / window['filename'])[0]['duration']) == pytest.approx(60, abs=0.03)


def test_collect_measured_stereo_and_synchronized_video(tmp_path, monkeypatch, media_files):
    recognizer = SimpleNamespace(transcribe=lambda path, deadline_at: [
        {'start_seconds': 1.5, 'end_seconds': 2.5, 'text': 'Spoken context', 'needs_review': True}])
    collector = _collector(tmp_path, monkeypatch, media_files, recognizer)
    output = tmp_path / 'evidence'
    result = collector.collect(BILI, ('narration', 'music', 'sound_effects'), evidence_dir=output)
    assert not result['warnings']
    assert result['duration_seconds'] == 14
    assert [(row['start_seconds'], row['end_seconds']) for row in result['windows']] == [(0, 7), (7, 14)]
    first, second = result['windows']
    assert first['measurements']['quiet_intervals'][0] == {'start_seconds': 0.0, 'end_seconds': 1.0}
    assert any(0.9 <= change['at_seconds'] <= 1.1 for change in first['measurements']['level_changes'])
    assert second['speech'][0]['start_seconds'] == 8.5
    assert second['speech'][0]['needs_review'] is True
    for row in result['windows']:
        assert not row['warnings']
        assert row['speech_status'] == 'observed'
        assert row['measurements']['scope'] == 'source_mix'
        audio = output / row['filename']
        assert row['measurements']['audio_sha256'] == sha256(audio.read_bytes()).hexdigest()
        assert _streams(audio)[0]['channels'] == 2
        assert {'video', 'audio'} == {stream['codec_type'] for stream in _streams(output / row['visual_filename'])}
        assert row['waveform_path'].read_bytes().startswith(b'\x89PNG')
        assert row['spectrogram_path'].read_bytes().startswith(b'\x89PNG')
        assert len(row['frames']) == 2
        assert all(row['start_seconds'] <= frame['at_seconds'] < row['end_seconds'] for frame in row['frames'])
        assert all(frame['path'].read_bytes().startswith(b'\xff\xd8\xff') for frame in row['frames'])
        assert all(frame['sha256'] == sha256(frame['path'].read_bytes()).hexdigest() for frame in row['frames'])
    assert all(path.is_file() for path in output.iterdir())


def test_bilibili_audio_uses_probed_end_and_rejects_short_decode(tmp_path, monkeypatch, media_files):
    short_audio = tmp_path / 'short.m4a'
    _run('ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=13',
         '-c:a', 'aac', '-movflags', '+faststart', str(short_audio))
    collector = _collector(tmp_path, monkeypatch, {**media_files, AUDIO: short_audio.read_bytes()})
    output = tmp_path / 'evidence'
    result = collector.collect(BILI, ('music',), evidence_dir=output)
    first, last = result['windows']
    assert result['duration_seconds'] == 14
    assert first['start_seconds'] == 0
    assert first['end_seconds'] == pytest.approx(6.5, abs=0.001)
    assert last['start_seconds'] == pytest.approx(6.5, abs=0.001)
    assert last['end_seconds'] == pytest.approx(13, abs=0.001)
    assert float(_streams(output / last['filename'])[0]['duration']) == pytest.approx(6.5, abs=0.03)

    monkeypatch.setattr(collector, '_audio_coverage_end', lambda proxy, budget: 14)
    with pytest.raises(ServiceError, match='sound_learning_audio_incomplete'):
        collector.collect(BILI, ('music',), evidence_dir=tmp_path / 'truncated')


def test_direct_video_and_missing_audio(tmp_path, monkeypatch, media_files):
    collector = _collector(tmp_path, monkeypatch, media_files)
    output = tmp_path / 'evidence'
    result = collector.collect(DIRECT, ('music',), evidence_dir=output)
    assert result['source_id'].startswith('https-media:')
    assert not result['warnings']
    for row in result['windows']:
        assert (output / row['filename']).is_file()
        assert 'visual_filename' not in row and row['speech'] == []
        assert row['speech_status'] == 'unavailable'
    missing = collector.collect('https://example.org/no-audio.mp4', ('music',), evidence_dir=tmp_path / 'missing')
    assert missing['windows'] == [] and missing['warnings'] == ['sound_learning_no_audio']


def test_music_only_retains_caption_and_checks_uncovered_windows(tmp_path, monkeypatch, media_files):
    recognizer = SimpleNamespace(transcribe=lambda path, deadline_at: [])
    collector = _collector(tmp_path, monkeypatch, media_files, recognizer)
    monkeypatch.setattr(collector.source, '_captions', lambda *args: (
        [{'start_seconds': 1, 'end_seconds': 2, 'text': 'Clip narration'}], 'platform_captions'))
    result = collector.collect(BILI, ('music',), evidence_dir=tmp_path / 'evidence')
    first, second = result['windows']
    assert first['speech_status'] == 'observed' and first['speech'][0]['text'] == 'Clip narration'
    assert second['speech_status'] == 'no_speech' and second['speech'] == []


def test_video_failure_keeps_audio_and_reports_visual_gap(tmp_path, monkeypatch, media_files):
    collector = _collector(tmp_path, monkeypatch, {**media_files, VIDEO: b'not playable'})
    output = tmp_path / 'evidence'
    result = collector.collect(BILI, ('music', 'sound_effects'), evidence_dir=output)
    for row in result['windows']:
        assert set(row['warnings']) == {'sound_learning_visual_unavailable', 'sound_learning_transcription_unavailable'}
        assert (output / row['filename']).is_file()
        assert 'visual_filename' not in row
