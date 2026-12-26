from fractions import Fraction
import json
import shutil
import subprocess

import pytest

from agent_service.contracts import ServiceError
from video_workbench import production_review_pair as pair


@pytest.fixture(scope='module')
def clips(tmp_path_factory):
    if not (shutil.which('ffmpeg') and shutil.which('ffprobe')):
        pytest.skip('requires ffmpeg and ffprobe')
    root = tmp_path_factory.mktemp('source')

    def make(color, frames, fps=24, size='96x64'):
        path = root / (color + '.mp4')
        # An AAC track longer than the video must not change the join point.
        subprocess.run([
            'ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i',
            f'color={color}:size={size}:rate={fps}:duration={frames / fps:.6f}',
            '-f', 'lavfi', '-i', 'sine=duration=1:sample_rate=48000', '-c:a', 'aac',
            '-threads', '1', '-c:v', 'libx264', '-frames:v', str(frames), str(path)],
            check=True, timeout=10)
        return path.read_bytes()

    return make('red', 7), make('blue', 11), make('green', 11, 25), make('yellow', 11, size='64x64')


def test_silent_bit_exact_pair_has_every_original_frame_on_the_review_clock(clips, tmp_path):
    first, second = clips[:2]
    raw = pair.pair_media(first, second, 7, 11)
    assert raw == pair.pair_media(first, second, 7, 11)

    def probe(media):
        path = tmp_path / 'source.mp4'
        path.write_bytes(media)
        info = json.loads(subprocess.check_output([
            'ffprobe', '-v', 'error', '-show_entries',
            'stream=codec_type,time_base:packet=stream_index,pts,data_hash', '-show_data_hash', 'sha256',
            '-of', 'json', '-i', str(path)], timeout=10))
        samples = sorted((p['pts'], p['data_hash']) for p in info['packets'] if p['stream_index'] == 0)
        return [s['codec_type'] for s in info['streams']], info['streams'][0]['time_base'], samples

    streams, clock, frames = probe(raw)
    assert streams == ['video']
    source_streams, _, left = probe(first)
    assert source_streams == ['video', 'audio']
    assert [pts * Fraction(clock) for pts, _ in frames] == [Fraction(i, 24) for i in range(18)]
    assert [h for _, h in frames] == [h for _, h in left + probe(second)[2]]


def test_wrong_frame_counts_rate_resolution_and_corruption_fail_closed(clips):
    first, second, wrong_rate, wrong_size = clips
    for candidate, n in ((second, 10), (second, 12), (wrong_rate, 11), (wrong_size, 11), (second[:64], 11)):
        with pytest.raises(ServiceError, match='production_review_pair_media_invalid'):
            pair.pair_media(first, candidate, 7, n)


def test_bounds_are_checked_before_launching_tools(monkeypatch):
    monkeypatch.setattr(pair, '_run', lambda *_: pytest.fail('must reject before probing'))
    raw = b'0000ftyp'
    for n in (True, None, 0, -1, 1.0, 92 * 24):
        with pytest.raises(ServiceError, match='production_review_pair_frames_invalid'):
            pair.pair_media(raw, raw, 1, n)
    for bad in (None, '', b'', b'bad mp4', bytearray(raw)):
        with pytest.raises(ServiceError, match='production_review_pair_media_invalid'):
            pair.pair_media(bad, raw, 1, 1)
    monkeypatch.setattr(pair, 'MAX_MEDIA_BYTES', 15)
    with pytest.raises(ServiceError, match='production_review_pair_size_invalid'):
        pair.pair_media(raw, raw, 1, 1)


def test_common_time_budget_and_missing_executable(monkeypatch):
    def unavailable(*args, **kwargs):
        raise FileNotFoundError()

    monkeypatch.setattr(subprocess, 'run', unavailable)
    with pytest.raises(ServiceError, match='production_review_pair_unavailable'):
        pair.pair_media(b'0000ftyp', b'0000ftyp', 1, 1)
    monkeypatch.setattr(pair, '_TIMEOUT', 0)
    with pytest.raises(ServiceError, match='production_review_pair_timeout'):
        pair.pair_media(b'0000ftyp', b'0000ftyp', 1, 1)


@pytest.mark.parametrize('damage', ['frame_pts', 'packet_hash', 'extra_stream'])
def test_recheck_joined_media_before_returning_bytes(clips, monkeypatch, damage):
    run = pair._run

    def alter_output(root, deadline, command):
        raw = run(root, deadline, command)
        if command[0] != 'ffprobe' or command[-1] != 'pair.mp4':
            return raw
        info = json.loads(raw)
        rows = info['packets_and_frames']
        if damage == 'frame_pts':
            [f for f in rows if f['type'] == 'frame'][7]['pts'] += 1
        elif damage == 'packet_hash':
            next(p for p in rows if p['type'] == 'packet')['data_hash'] = 'changed'
        else:
            info['format']['nb_streams'] = 2
        return json.dumps(info).encode()

    monkeypatch.setattr(pair, '_run', alter_output)
    with pytest.raises(ServiceError, match='production_review_pair_media_invalid'):
        pair.pair_media(*clips[:2], 7, 11)
