from copy import deepcopy
from hashlib import sha256
import shutil
import subprocess

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench import production_review_grid as grid


COVERAGE = dict(first=2, last=12, crop=[16, 8, 480, 144])


@pytest.fixture(scope='module')
def movie(tmp_path_factory):
    if not (shutil.which('ffmpeg') and shutil.which('ffprobe')):
        pytest.skip('requires ffmpeg and ffprobe')
    path = tmp_path_factory.mktemp('image-grid') / 'source.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-f', 'lavfi', '-i',
        'testsrc2=size=512x160:rate=24', '-f', 'lavfi', '-i', 'sine=duration=1:sample_rate=48000',
        '-c:a', 'aac', '-c:v', 'libx264', '-threads', '1', '-frames:v', '15', str(path)],
        check=True, timeout=20)
    return path


@pytest.fixture(scope='module')
def built(movie):
    return grid.build(movie.read_bytes(), 15, 103, COVERAGE)


def _crop(frame, width, height, x, y):
    # Extract a 480x144 image independently from a raw decoded YUV420p frame.
    result = bytearray()
    for start, step in [(0, 1), (width * height, 2), (width * height * 5 // 4, 2)]:
        for line in range(y // step, (y+144) // step):
            left = start + (line*width+x) // step
            result.extend(frame[left:left + 480 // step])
    return bytes(result)


def test_every_decoded_tile_has_its_original_pixels_number_and_hash(movie, built):
    media, manifest = built
    assert grid.build(movie.read_bytes(), 15, 103, COVERAGE) == built
    assert grid.validate(manifest, sha256(movie.read_bytes()).hexdigest(), 15, 103, COVERAGE)
    assert manifest['media_sha256'] == sha256(media).hexdigest()
    assert [len(p['tiles']) for p in manifest['pages']] == [8, 3]
    def decode(data):
        return subprocess.run(['ffmpeg', '-v', 'error', '-i', data, '-map', '0:v', '-an',
            '-pix_fmt', 'yuv420p', '-f', 'rawvideo', 'pipe:1'], input=media if data == 'pipe:0' else None,
            stdout=subprocess.PIPE, check=True, timeout=20).stdout
    original, decoded = decode(str(movie)), decode('pipe:0')
    assert len(decoded) == 960 * 672 * 3
    length = 960 * 672 * 3 // 2
    labels = set()
    for i, page in enumerate(manifest['pages']):
        pixels = decoded[i*length:(i+1)*length]
        assert sha256(pixels).hexdigest() == page['sha256']
        for pos, tile in enumerate(page['tiles']):
            n = 2 + i*8 + pos
            assert (tile['frame'], tile['global_frame']) == (n, n+103)
            x, y = (pos % 2)*480, (pos // 2)*168
            labels.add(b''.join(pixels[j*960+x:j*960+x+480] for j in range(y, y+24)))
            actual = _crop(pixels, 960, 672, x, y+24)
            assert actual == _crop(original[n*512*160*3//2:], 512, 160, 16, 8)
            assert tile['sha256'] == sha256(actual).hexdigest()
    assert len(labels) == 11
    empty = _crop(decoded[length:], 960, 672, 480, 192)
    assert empty == bytes([16]) * (480*144) + bytes([128]) * (480*72)


@pytest.mark.parametrize('case', ['frame', 'global_frame', 'missing', 'source', 'tile_hash', 'page_hash'])
def test_changed_or_incomplete_inventory_rejected_even_with_new_seal(built, case):
    manifest = deepcopy(built[1])
    first = manifest['pages'][0]
    if case in ('frame', 'global_frame'):
        first['tiles'][0][case] += 1
    if case == 'missing':
        first['tiles'].pop()
    if case == 'source':
        first['tiles'][0]['source_sha256'] = 'invalid'
    if case == 'tile_hash':
        first['tiles'][0]['sha256'] = ''
    if case == 'page_hash':
        first['sha256'] = 'x' * 64
    manifest.pop('sha256')
    manifest['sha256'] = digest(manifest)
    with pytest.raises(ServiceError, match=grid.ERROR):
        grid.validate(manifest, manifest['source_sha256'], 15, 103, COVERAGE)


def test_bounds_before_probe(monkeypatch):
    monkeypatch.setattr(grid, '_probe', lambda *args: pytest.fail('must reject before reading source'))
    for changes in (dict(first=True), dict(first=-1), dict(last=300), dict(first=14), dict(last=194),
                    dict(crop=[-1, 4, 100, 100]), dict(crop=[1, 2, 300]), dict(crop=[1, 2, 0, 90])):
        with pytest.raises(ServiceError, match=grid.ERROR):
            grid.build(b'0000ftyp', 265, 4095, dict(COVERAGE, **changes))


def test_probe_rejects_wrong_frame_count_crop_and_bad_output(movie, monkeypatch):
    raw = movie.read_bytes()
    for count, coverage in ((16, COVERAGE), (15, dict(COVERAGE, crop=[36, 8, 480, 144]))):
        with pytest.raises(ServiceError, match=grid.ERROR):
            grid.build(raw, count, 103, coverage)
    decode = grid._decode
    def changed(root, deadline, name, *args):
        data = decode(root, deadline, name, *args)
        return data if name == 'source.mp4' else data[:-1] + bytes([data[-1] ^ 1])
    monkeypatch.setattr(grid, '_decode', changed)
    with pytest.raises(ServiceError, match=grid.ERROR):
        grid.build(raw, 15, 103, COVERAGE)
