"""Advisory picture changes between two renders on the same 24 fps shot clock."""

from fractions import Fraction
import json
from pathlib import Path
import subprocess
import tempfile
import time

import numpy as np


_WIDTH, _HEIGHT = 160, 90
_FRAME_BYTES = _WIDTH * _HEIGHT * 3
_MAX_FRAMES = 92 * 24
_MAX_BYTES = 512 * 1024 * 1024
_TIMEOUT = 30
_PIXEL_DELTA = 24
_RISK_FRACTION = 0.01


def _run(argv, deadline, stdout=subprocess.PIPE):
    left = deadline - time.monotonic()
    if left <= 0:
        raise subprocess.TimeoutExpired(argv[0], _TIMEOUT)
    return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=stdout,
                          stderr=subprocess.DEVNULL, check=True, timeout=left).stdout


def _decode(source, path, dest, count, deadline):
    # A seekable file also handles MP4s whose movie header follows the samples.
    path.write_bytes(source)
    input_args = ['-protocol_whitelist', 'file', '-f', 'mov', '-i', str(path)]
    info = json.loads(_run([
        'ffprobe', '-v', 'error', '-select_streams', 'v:0',
        '-read_intervals', f'%+#{count + 1}', '-show_entries',
        'stream=width,height,time_base,avg_frame_rate:packet=pts,duration',
        '-of', 'json', *input_args], deadline))
    stream, = info['streams']
    shape = stream['width'], stream['height']
    # MP4 packet order can differ from presentation order for B frames.
    step = Fraction(1, 24) / Fraction(stream['time_base'])
    packets = info['packets']
    if (min(shape) <= 0 or max(shape) > 4096 or Fraction(stream['avg_frame_rate']) != 24
            or len(packets) != count or step <= 0 or step.denominator != 1
            or sorted(p['pts'] for p in packets) != [i * step.numerator for i in range(count)]
            or any(p['duration'] != step.numerator for p in packets)):
        raise ValueError('incompatible clip clock')
    # Never duplicate or drop frames to force an apparent match. One extra
    # frame detects overflow. Scratch output stays on disk, read one pair at a time.
    _run(['ffmpeg', '-v', 'error', '-nostdin', '-xerror', '-threads', '1',
          '-max_pixels', '16777216', *input_args, '-map', '0:v:0', '-an',
          '-filter_threads', '1', '-vf', f'scale={_WIDTH}:{_HEIGHT}:flags=area',
          '-frames:v', str(count + 1), '-fps_mode', 'passthrough', '-threads', '1',
          '-pix_fmt', 'rgb24', '-f', 'rawvideo', 'pipe:1'], deadline, dest)
    if dest.tell() != count * _FRAME_BYTES:
        raise ValueError('unexpected decoded frame count')
    dest.seek(0)
    return shape


def _frame_delta(left, right):
    a = np.frombuffer(left.read(_FRAME_BYTES), dtype=np.uint8)
    b = np.frombuffer(right.read(_FRAME_BYTES), dtype=np.uint8)
    delta = np.abs(np.subtract(a, b, dtype=np.int16)).reshape(_HEIGHT, _WIDTH, 3)
    # Ignore small codec residuals and isolated points on high-contrast edges.
    mask = delta.max(axis=2) >= _PIXEL_DELTA
    if not mask.any():
        return 0, None
    padded = np.pad(mask.view(np.uint8), 1)
    neighbors = (padded[:-2, 1:-1] + padded[2:, 1:-1]
                 + padded[1:-1, :-2] + padded[1:-1, 2:])
    y, x = np.nonzero(mask & (neighbors >= 2))
    if x.size < 4:
        return 0, None
    return x.size, [int(x.min()), int(y.min()), int(x.max()) + 1, int(y.max()) + 1]


def _measure(left, right, bounds, issues, deadline):
    shots, outside, changed = [], 0, 0
    for start, end in zip(bounds, bounds[1:]):
        targeted = any(start <= i < end for i in issues) if issues else None
        peak, peak_frame, box, hits = 0, None, None, 0
        for n in range(start, end):
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired('revision_diff', _TIMEOUT)
            pixels, area = _frame_delta(left, right)
            if not pixels:
                continue
            hits += 1
            if pixels > peak:
                peak, peak_frame = pixels, n
            box = area if box is None else [
                min(box[0], area[0]), min(box[1], area[1]),
                max(box[2], area[2]), max(box[3], area[3])]
        shots.append(dict(start_frame=start, end_frame=end, targeted=targeted,
                          changed_frames=hits, changed_box=box, peak_frame=peak_frame,
                          peak_fraction=round(peak / (_WIDTH * _HEIGHT), 6)))
        changed += hits
        if targeted is False:
            outside += hits
    ranked = sorted(shots, key=lambda s: -s['peak_fraction'])
    risks = [s['peak_frame'] for s in ranked
             if s['targeted'] is False and s['peak_fraction'] >= _RISK_FRACTION][:4]
    return dict(status='risk' if risks else 'measured', frame_count=bounds[-1],
                width=_WIDTH, height=_HEIGHT, risk_frames=sorted(risks), shots=shots,
                changed_frames=changed, outside_changed_frames=outside if issues else None,
                peak_frame=ranked[0]['peak_frame'], peak_fraction=ranked[0]['peak_fraction'])


def revision_diff(before: bytes, after: bytes, *, frame_count: int, action_cuts: list,
                  issue_frames: list) -> dict:
    """Compare video only. Bounds and boxes are half-open, relative to this clip.

    A risk identifies changes for inspection. No result is an aesthetic verdict.
    Absent issue locations leave the target scope unknown.
    """
    if (type(frame_count) is not int or not 1 <= frame_count <= _MAX_FRAMES
            or any(type(src) is not bytes or not 0 < len(src) <= _MAX_BYTES for src in (before, after))
            or any(type(group) not in (list, tuple) or len(group) > _MAX_FRAMES
                   or any(type(n) is not int or not 0 <= n < frame_count for n in group)
                   for group in (action_cuts, issue_frames)) or len(action_cuts) > 128):
        return dict(status='unavailable', reason='invalid_input')
    bounds = sorted({0, *action_cuts, frame_count})
    deadline = time.monotonic() + _TIMEOUT
    try:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryFile() as left, tempfile.TemporaryFile() as right:
            path = Path(tmp) / 'clip.mp4'
            original = _decode(before, path, left, frame_count, deadline)
            revised = _decode(after, path, right, frame_count, deadline)
            if original != revised:
                return dict(status='unavailable', reason='dimensions_changed')
            return _measure(left, right, bounds, set(issue_frames), deadline)
    except subprocess.TimeoutExpired:
        return dict(status='unavailable', reason='timeout')
    except (OSError, subprocess.SubprocessError):
        return dict(status='unavailable', reason='decode_failed')
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return dict(status='unavailable', reason='invalid_clock')
