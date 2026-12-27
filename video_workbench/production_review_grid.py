"""Every crop in a review sheet comes from one exact 24 fps source frame."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import re
import subprocess
import tempfile
import time

from agent_service.contracts import ServiceError, digest
from agent_service.profiles.video_animation_review import MAX_FRAMES
from .production_review_pair import _probe, _run, _MAX_FRAMES, _TIMEOUT
from .visual_sampling_http import MAX_MEDIA_BYTES


ERROR = 'production_review_grid_invalid'
_LABEL = 24
_HASH = re.compile('[0-9a-f]{64}')
# Five-bit rows keep the labels reproducible even in workers without fonts.
_FONT = {
    '0': (14, 17, 19, 21, 25, 17, 14), '1': (4, 12, 4, 4, 4, 4, 14),
    '2': (14, 17, 1, 2, 4, 8, 31), '3': (30, 1, 1, 14, 1, 1, 30),
    '4': (2, 6, 10, 18, 31, 2, 2), '5': (31, 16, 16, 30, 1, 1, 30),
    '6': (14, 16, 16, 30, 17, 17, 14), '7': (31, 1, 2, 4, 8, 8, 8),
    '8': (14, 17, 17, 14, 17, 17, 14), '9': (14, 17, 17, 15, 1, 1, 14),
    'F': (31, 16, 16, 30, 16, 16, 16), 'G': (14, 17, 16, 23, 17, 17, 14),
    ' ': (0,) * 7,
}


def _require(ok):
    if not ok:
        raise ServiceError(ERROR, 409)


def _layout(count, offset, coverage, columns=2, compact=False):
    _require(type(columns) is int and columns in (2,4))
    _require(type(count) is int and 0 < count <= _MAX_FRAMES
             and type(offset) is int and 0 <= offset <= 99_999_999 - count
             and type(coverage) is dict and set(coverage) == {'first', 'last', 'crop'})
    first, last, crop = coverage['first'], coverage['last'], coverage['crop']
    _require(type(first) is int and type(last) is int and 0 <= first <= last < count
             and last - first < MAX_FRAMES * columns * 4 and type(crop) is list and len(crop) == 4
             and all(type(n) is int and 0 <= n <= 4096 for n in crop))
    x, y, w, h = crop
    _require(w >= 2 and h >= 2 and x + w <= 4096 and y + h <= 4096)
    _require(type(compact) is bool)
    if compact:
        _require(columns == 4 and offset == 0 and crop == [0, 0, 1280, 720])
        return 192, 108, 192
    scale = min(480 / w, 180 / h)
    width, height = round(w * scale / 2) * 2, round(h * scale / 2) * 2
    _require(width >= 2 and height >= 2)
    return max(224, width), height, width


def _header(source, count, offset, coverage, columns=2, compact=False):
    w, h, _ = _layout(count, offset, coverage, columns, compact)
    return dict(schema='video.review-grid.v1', source_sha256=source, frame_count=count,
                shot_offset=offset, coverage=deepcopy(coverage), fps=24, columns=columns, rows=4,
                tile_width=w, tile_height=h, label_height=_LABEL, pixel_format='yuv420p')


def validate(manifest, source_sha256, frame_count, shot_offset, coverage, *, columns=2, compact=False):
    """Check the full inventory and source binding, including the partial last page."""
    try:
        header = _header(source_sha256, frame_count, shot_offset, coverage, columns, compact)
        pages = manifest['pages']
        _require(_HASH.fullmatch(source_sha256) and _HASH.fullmatch(manifest['media_sha256'])
                 and type(pages) is list and len(pages) == (coverage['last'] - coverage['first']) // (columns * 4) + 1)
        n = coverage['first']
        for i, page in enumerate(pages):
            _require(set(page) == {'index', 'sha256', 'tiles'} and type(page['index']) is int
                     and page['index'] == i and _HASH.fullmatch(page['sha256'])
                     and type(page['tiles']) is list and len(page['tiles']) == min((columns * 4), coverage['last'] + 1 - n))
            for tile in page['tiles']:
                _require(set(tile) == {'frame', 'global_frame', 'sha256', 'source_sha256'}
                         and type(tile['frame']) is int and type(tile['global_frame']) is int
                         and tile['frame'] == n and tile['global_frame'] == shot_offset + n
                         and _HASH.fullmatch(tile['sha256']) and _HASH.fullmatch(tile['source_sha256']))
                n += 1
        header.update(pages=pages, media_sha256=manifest['media_sha256'])
        _require(manifest == dict(header, sha256=digest(header)))
        return True
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise ServiceError(ERROR, 409) from error


def _stamp(page, pos, stride, text, cell_width):
    scale = min(3, (cell_width - 12) // (len(text) * 6))
    for i, char in enumerate(text):
        for j, bits in enumerate(_FONT[char]):
            line = bytes(235 if bits & (16 >> k) else 16 for k in range(5) for _ in range(scale))
            for dy in range(scale):
                start = pos + 6 + i * 6 * scale + ((24 - scale * 7) // 2 + j * scale + dy) * stride
                page[start:start + len(line)] = line


def _page(w, h, offset, first, frames, packets, columns=2):
    width, height = w * columns, (h + _LABEL) * 4
    pixels = width * height
    page = bytearray([16]) * pixels + bytearray([128]) * (pixels // 2)
    area = w * h
    tiles = []
    for i, frame in enumerate(frames):
        x, y = i % columns * w, i // columns * (h + _LABEL)
        n = first + i
        _stamp(page, y * width + x, width, f'F{n}  G{offset+n}', w)
        # Copy each plane without converting or re-sampling any more pixels.
        for src, dst, divisor in ((0, 0, 1), (area, pixels, 2), (area * 5 // 4, pixels * 5 // 4, 2)):
            length = w // divisor
            dest = dst + ((y + _LABEL) // divisor) * (width // divisor) + x // divisor
            for _ in range(h // divisor):
                page[dest:dest + length] = frame[src:src + length]
                src += length
                dest += width // divisor
        tiles.append(dict(frame=n, global_frame=offset+n, sha256=sha256(frame).hexdigest(),
                          source_sha256=packets[n].split(':')[-1].lower()))
    return page, tiles


def _decode(root, deadline, name, count, filters):
    return _run(root, deadline, [
        'ffmpeg', '-v', 'error', '-nostdin', '-xerror', '-protocol_whitelist', 'file',
        '-f', 'mov', '-max_streams', '2', '-threads', '1', '-max_pixels', '16777216',
        '-codec_whitelist', 'h264,aac', '-err_detect', 'explode', '-noautorotate', '-i', name,
        '-map', '0:v:0', '-an', '-filter_threads', '1', '-vf', filters,
        '-fps_mode', 'passthrough', '-frames:v', str(count), '-threads', '1',
        '-pix_fmt', 'yuv420p', '-f', 'rawvideo', 'pipe:1'])


def build(raw, frame_count, shot_offset, coverage, *, columns=2, compact=False):
    """Shuttle one page per silent frame. Hash the YUV420p tiles and complete pages."""
    w, h, scaled = _layout(frame_count, shot_offset, coverage, columns, compact)
    _require(type(raw) is bytes and raw[4:8] == b'ftyp' and len(raw) <= MAX_MEDIA_BYTES)
    manifest = _header(sha256(raw).hexdigest(), frame_count, shot_offset, coverage, columns, compact)
    first, last = coverage['first'], coverage['last']
    count = last - first + 1
    x, y, cw, ch = coverage['crop']
    deadline = time.monotonic() + _TIMEOUT
    try:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'source.mp4').write_bytes(raw)
            source, packets = _probe(root, deadline, 'source.mp4', frame_count)
            _require(x + cw <= source[0] and y + ch <= source[1])
            filters = (f'trim=start_frame={first}:end_frame={last+1},crop={cw}:{ch}:{x}:{y}:exact=1,'
                       f'scale={scaled}:{h}:flags=area+accurate_rnd+bitexact,pad={w}:{h}:(ow-iw)/2:0')
            tiles = memoryview(_decode(root, deadline, 'source.mp4', count, filters))
            size = w * h * 3 // 2
            _require(len(tiles) == size * count)
            pages = []
            with (root / 'pages.yuv').open('wb') as f:
                for start in range(0, count, (columns * 4)):
                    frames = [tiles[n*size:(n+1)*size] for n in range(start, min(start+(columns * 4), count))]
                    page, cells = _page(w, h, shot_offset, first+start, frames, packets, columns)
                    pages.append(dict(index=len(pages), sha256=sha256(page).hexdigest(), tiles=cells))
                    f.write(page)
            _run(root, deadline, [
                'ffmpeg', '-v', 'error', '-nostdin', '-xerror', '-f', 'rawvideo', '-pix_fmt', 'yuv420p',
                '-video_size', f'{columns*w}x{4*(h+_LABEL)}', '-framerate', '24', '-i', 'pages.yuv', '-an',
                '-c:v', 'libx264', '-qp', '0', '-threads', '1', '-preset', 'veryfast', '-g', '1',
                '-map_metadata', '-1', '-fflags', '+bitexact', '-flags:v', '+bitexact',
                '-movflags', '+faststart', '-f', 'mp4', 'grid.mp4'])
            output = root / 'grid.mp4'
            _require(0 < output.stat().st_size <= MAX_MEDIA_BYTES)
            signature, _ = _probe(root, deadline, 'grid.mp4', len(pages), silent=True)
            _require(signature[:3] == (columns*w, 4*(h+_LABEL), 'yuv420p'))
            decoded = memoryview(_decode(root, deadline, 'grid.mp4', len(pages), 'null'))
            length = len(page)
            _require(len(decoded) == length * len(pages) and all(
                sha256(decoded[i*length:(i+1)*length]).hexdigest() == p['sha256'] for i, p in enumerate(pages)))
            media = output.read_bytes()
            manifest.update(pages=pages, media_sha256=sha256(media).hexdigest())
            manifest['sha256'] = digest(manifest)
            validate(manifest, manifest['source_sha256'], frame_count, shot_offset, coverage,
                     columns=columns, compact=compact)
            return media, manifest
    except subprocess.TimeoutExpired as error:
        raise ServiceError('production_review_grid_timeout', 504) from error
    except OSError as error:
        raise ServiceError('production_review_grid_unavailable', 503) from error
    except (subprocess.CalledProcessError, ValueError, KeyError, TypeError, ZeroDivisionError) as error:
        raise ServiceError(ERROR, 409) from error
