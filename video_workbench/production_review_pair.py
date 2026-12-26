"""Make a silent, frame-exact reference + candidate reel for visual review only."""
from fractions import Fraction
import json
from pathlib import Path
import subprocess
import tempfile
import time

from agent_service.contracts import ServiceError
from .visual_sampling_http import MAX_MEDIA_BYTES


_TIMEOUT = 60
_MAX_FRAMES = 92 * 24


def _run(root, deadline, command):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired(command[0], _TIMEOUT)
    result = subprocess.run(command, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, check=True, timeout=remaining)
    # ffprobe may report a corrupt frame yet return a successful exit code.
    if result.stderr:
        raise ValueError('media error')
    return result.stdout


def _probe(root, deadline, name, count, *, silent=False):
    info = json.loads(_run(root, deadline, [
        'ffprobe', '-v', 'error', '-protocol_whitelist', 'file', '-f', 'mov',
        '-max_streams', '2', '-threads', '1', '-max_pixels', '16777216',
        '-codec_whitelist', 'h264,aac', '-err_detect', 'explode', '-select_streams', 'v',
        '-read_intervals', f'%+#{count + 1}', '-show_data_hash', 'sha256', '-show_entries',
        'packet=pts,duration,data_hash:frame=pts:format=nb_streams:stream=index,codec_name,'
        'width,height,pix_fmt,time_base,avg_frame_rate,nb_frames,duration_ts,extradata_hash',
        '-of', 'json', '-i', name]))
    stream, = info['streams']
    if (stream['index'] != 0 or stream['codec_name'] != 'h264'
            or (silent and info['format']['nb_streams'] != 1)
            or not 0 < stream['width'] <= 4096 or not 0 < stream['height'] <= 4096):
        raise ValueError('unsupported stream')
    step = Fraction(1, 24) / Fraction(stream['time_base'])
    entries = info['packets_and_frames']
    # B-frame packet order follows decoding order. Bind each compressed
    # sample to the actual presentation order and verify the decoder too.
    packets = sorted((p for p in entries if p['type'] == 'packet'), key=lambda p: p['pts'])
    frames = [f['pts'] for f in entries if f['type'] == 'frame']
    if (step <= 0 or step.denominator != 1 or Fraction(stream['avg_frame_rate']) != 24
            or int(stream['nb_frames']) != count or stream['duration_ts'] != count * step
            or frames != [i * step.numerator for i in range(count)]
            or [p['pts'] for p in packets] != frames or any(p['duration'] != step for p in packets)):
        raise ValueError('unexpected frame clock')
    signature = tuple(stream[k] for k in ('width', 'height', 'pix_fmt', 'time_base', 'extradata_hash'))
    return signature, [p['data_hash'] for p in packets]


def pair_media(first, second, first_frames, second_frames):
    """Return reference frames followed by candidate frames on a zero-based 24 fps clock."""
    if (any(type(n) is not int or n <= 0 for n in (first_frames, second_frames))
            or first_frames + second_frames > _MAX_FRAMES):
        raise ServiceError('production_review_pair_frames_invalid', 409)
    if any(type(raw) is not bytes or raw[4:8] != b'ftyp' for raw in (first, second)):
        raise ServiceError('production_review_pair_media_invalid', 409)
    if len(first) + len(second) > MAX_MEDIA_BYTES:
        raise ServiceError('production_review_pair_size_invalid', 413)
    deadline = time.monotonic() + _TIMEOUT
    try:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'first.mp4').write_bytes(first)
            (root / 'second.mp4').write_bytes(second)
            left, before = _probe(root, deadline, 'first.mp4', first_frames)
            right, after = _probe(root, deadline, 'second.mp4', second_frames)
            if left != right:
                raise ValueError('incompatible stream configuration')
            # AAC priming can shift frame zero. Copy video PTS, pin the join
            # to video duration, and keep AVC packets in their original format.
            (root / 'pair.txt').write_text(
                f'file first.mp4\nduration {first_frames / 24:.9f}\nfile second.mp4\n', encoding='ascii')
            _run(root, deadline, [
                'ffmpeg', '-v', 'error', '-nostdin', '-xerror', '-copyts', '-protocol_whitelist', 'file',
                '-f', 'concat', '-safe', '1', '-auto_convert', '0', '-i', 'pair.txt',
                '-map', '0:v:0', '-c:v', 'copy', '-an', '-map_metadata', '-1', '-map_chapters', '-1',
                '-fflags', '+bitexact', '-fs', str(MAX_MEDIA_BYTES), '-f', 'mp4', 'pair.mp4'])
            output = root / 'pair.mp4'
            if not 0 < output.stat().st_size <= MAX_MEDIA_BYTES:
                raise ServiceError('production_review_pair_size_invalid', 413)
            joined, samples = _probe(root, deadline, 'pair.mp4', first_frames + second_frames, silent=True)
            if joined != left or samples != before + after:
                raise ValueError('video samples changed')
            return output.read_bytes()
    except subprocess.TimeoutExpired as error:
        raise ServiceError('production_review_pair_timeout', 504) from error
    except OSError as error:
        raise ServiceError('production_review_pair_unavailable', 503) from error
    except (subprocess.CalledProcessError, ValueError, KeyError, TypeError, ZeroDivisionError) as error:
        raise ServiceError('production_review_pair_media_invalid', 409) from error
