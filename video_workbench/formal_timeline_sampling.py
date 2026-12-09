"""Shot-aware evidence from an immutable formal film and its declared clock."""
from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from fractions import Fraction
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time

from PIL import Image, ImageChops

from agent_service.contracts import ServiceError, digest
from .hyperframes_film_limits import FPS, MAX_FRAMES as MAX_FILM_FRAMES
from .visual_sampling import MAX_FRAMES, MAX_IMAGE_BYTES, MAX_TOTAL_BYTES, require


STRATEGY = 'formal_timeline'
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}\Z')
_CLOCK_SCOPE = 'decoded_presentation_pts_matches_declared_zero_based_cfr'
_VISUAL_SIZE = (96, 54)
_VISUAL_STRIDE = 6
_DECODE_TIMEOUT = 120


def validate_timeline(timeline):
    code = 'visual_sampling_formal_timeline_invalid'
    require(type(timeline) is dict and set(timeline) == {'fps', 'frame_count', 'shots', 'state_windows'}, code)
    fps, frame_count = timeline['fps'], timeline['frame_count']
    require(type(fps) is int and fps == FPS
            and type(frame_count) is int and 1 <= frame_count <= MAX_FILM_FRAMES, code)
    shots, windows = timeline['shots'], timeline['state_windows']
    require(type(shots) is list and 0 < len(shots) <= MAX_FRAMES
            and type(windows) is list and len(windows) <= MAX_FRAMES, code)
    bounds = {}
    cursor = 0
    for row in shots:
        require(type(row) is dict and set(row) == {'shot_id', 'start_frame', 'end_frame'}, code)
        shot_id, start, end = row['shot_id'], row['start_frame'], row['end_frame']
        require(type(shot_id) is str and _ID.fullmatch(shot_id) and shot_id not in bounds
                and type(start) is int and type(end) is int and cursor == start < end <= frame_count, code)
        bounds[shot_id] = (start, end)
        cursor = end
    require(cursor == frame_count, code)
    identities = set()
    for window in windows:
        require(type(window) is dict and set(window) == {'window_id', 'shot_id', 'start_frame', 'end_frame'}, code)
        window_id, shot_id = window['window_id'], window['shot_id']
        start, end = window['start_frame'], window['end_frame']
        require(type(window_id) is str and _ID.fullmatch(window_id) and window_id not in identities
                and type(shot_id) is str and shot_id in bounds
                and type(start) is int and type(end) is int, code)
        shot_start, shot_end = bounds[shot_id]
        require(shot_start <= start < end <= shot_end, code)
        identities.add(window_id)


def _run(argv, check, *, output_limit):
    start = time.monotonic()
    check()
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except OSError:
        raise ServiceError('visual_sampling_formal_decoder_unavailable', 503) from None
    with proc:
        try:
            while True:
                check()
                if time.monotonic() - start >= _DECODE_TIMEOUT:
                    raise ServiceError('visual_sampling_formal_decoder_timeout', 503)
                try:
                    stdout, _ = proc.communicate(timeout=.5)
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.communicate()
    check()
    require(proc.returncode == 0 and len(stdout) <= output_limit,
            'visual_sampling_formal_decode_failed')
    return stdout


def _presentation_clock(path, timeline, ffprobe, check):
    raw = _run([ffprobe, '-v', 'error', '-protocol_whitelist', 'file,pipe',
                '-select_streams', 'v:0', '-show_frames', '-show_streams',
                '-show_entries', 'stream=time_base,avg_frame_rate:frame=best_effort_timestamp',
                '-of', 'json', str(path)], check, output_limit=2*1024*1024)
    code = 'visual_sampling_formal_clock_changed'
    try:
        data = json.loads(raw)
        stream, = data['streams']
        time_base = Fraction(stream['time_base'])
        fps = Fraction(stream['avg_frame_rate'])
        pts = [int(row['best_effort_timestamp']) for row in data['frames']]
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        raise ServiceError(code, 409) from None
    require(time_base > 0 and fps == timeline['fps'] and len(pts) == timeline['frame_count']
            and all(pts_value * time_base == Fraction(index, fps)
                    for index, pts_value in enumerate(pts)), code, 409)
    return pts, [time_base.numerator, time_base.denominator]


def _visual_signal(path, frame_count, ffmpeg, check):
    width, height = _VISUAL_SIZE
    size = width * height * 3
    indices = range(0, frame_count, _VISUAL_STRIDE)
    raw = _run([ffmpeg, '-v', 'error', '-nostdin', '-protocol_whitelist', 'file,pipe',
                '-threads', '1', '-i', str(path), '-map', '0:v:0', '-an',
                '-vf', r'select=not(mod(n\,%d)),scale=%d:%d:flags=area' % (_VISUAL_STRIDE, width, height),
                '-filter_threads', '1', '-fps_mode', 'passthrough',
                '-pix_fmt', 'rgb24', '-threads', '1', '-f', 'rawvideo', 'pipe:1'],
               check, output_limit=len(indices)*size)
    require(len(raw) == len(indices)*size, 'visual_sampling_formal_signal_changed', 409)
    return {frame: Image.frombytes('RGB', _VISUAL_SIZE, raw[index*size:(index+1)*size])
            for index, frame in enumerate(indices)}


def _change_score(first, second):
    delta = ImageChops.difference(first, second)
    width, height = _VISUAL_SIZE
    scores = []
    for x in range(0, width, 16):
        for y in range(0, height, 18):
            histogram = delta.crop((x, y, x+16, y+18)).histogram()
            scores.append(sum((value % 256) * count for value, count in enumerate(histogram)) / (16*18*3))
    scores.sort(reverse=True)
    return sum(scores[:4]) / 4


def timeline_selection(timeline, signal=None):
    """Keep cut context and shot coverage. Rank local visual changes separately."""
    reasons = defaultdict(set)
    shots, windows = timeline['shots'], timeline['state_windows']
    for shot in shots:
        start, end = shot['start_frame'], shot['end_frame']
        # Include the exact neighboring frames and short context on both sides.
        context = min(6, (end - start - 1) // 2)
        for frame, reason in ((start, 'shot-start'), (start+context, 'shot-entering'),
                              ((start+end-1)//2, 'shot-middle'),
                              (end-1-context, 'shot-leaving'), (end-1, 'shot-end')):
            reasons[frame].add(reason)
    for window in windows:
        start, end = window['start_frame'], window['end_frame']
        for frame in {start, (start+end-1)//2, end-1}:
            reasons[frame].add('declared-state-window')
    require(len(reasons) <= MAX_FRAMES, 'visual_sampling_formal_timeline_frame_budget_exceeded', 413)
    if not signal:
        return dict(reasons)
    starts = [shot['start_frame'] for shot in shots]
    candidates = defaultdict(list)
    ordered = sorted(signal)
    for first, second in zip(ordered, ordered[1:]):
        shot = bisect_right(starts, first) - 1
        if shot == bisect_right(starts, second) - 1:
            score = _change_score(signal[first], signal[second])
            if score >= 1.5:
                candidates[shot].append((score, first, second))
    for local in candidates.values():
        ranked = sorted(local, key=lambda row: (-row[0], row[1]))
        _, first, second = ranked[0]
        reasons[first].add('visual-change-before')
        reasons[second].add('visual-change-after')
        for _, before, after in ranked[1:]:
            if abs(first-before) >= timeline['fps']:
                reasons[before].add('visual-change-before')
                reasons[after].add('visual-change-after')
                break
    require(len(reasons) <= MAX_FRAMES, 'visual_sampling_formal_timeline_frame_budget_exceeded', 413)
    return dict(reasons)


def sample_formal_timeline(path, timeline, check, *, ffmpeg='ffmpeg', ffprobe='ffprobe', scratch_root=None):
    validate_timeline(timeline)
    timeline_selection(timeline)  # Reject oversized declared scope before reading the MP4.
    pts, time_base = _presentation_clock(path, timeline, ffprobe, check)
    selection = timeline_selection(timeline, _visual_signal(path, timeline['frame_count'], ffmpeg, check))
    frames = sorted(selection)
    selector = '+'.join(r'eq(n\,%d)' % frame for frame in frames)
    starts = [shot['start_frame'] for shot in timeline['shots']]
    with TemporaryDirectory(prefix='timeline-', dir=scratch_root) as temporary:
        _run([ffmpeg, '-v', 'error', '-nostdin', '-protocol_whitelist', 'file,pipe',
              '-threads', '1', '-i', str(path), '-map', '0:v:0', '-an',
              '-vf', f"select={selector},scale='min(960,iw)':-2",
              '-filter_threads', '1', '-fps_mode', 'passthrough', '-q:v', '4', '-threads', '1',
              '-start_number', '0', str(Path(temporary) / '%06d.jpg')], check, output_limit=1024)
        images = sorted(Path(temporary).glob('*.jpg'))
        require(len(images) == len(frames), 'visual_sampling_formal_decode_failed')
        lengths = [image.stat().st_size for image in images]
        require(all(0 < size <= MAX_IMAGE_BYTES for size in lengths) and sum(lengths) <= MAX_TOTAL_BYTES,
                'visual_sampling_image_budget_exceeded', 413)
        rows = []
        for frame, image in zip(frames, images):
            check()
            shot = timeline['shots'][bisect_right(starts, frame)-1]
            window_ids = [window['window_id'] for window in timeline['state_windows']
                          if window['start_frame'] <= frame < window['end_frame']]
            rows.append(dict(raw=image.read_bytes(), mime='image/jpeg', frame_id=f'timeline-{frame:06d}',
                             frame_index=frame, shot_id=shot['shot_id'], selection_reasons=sorted(selection[frame]),
                             window_ids=window_ids, pts=pts[frame], time_base=time_base,
                             timestamp_seconds=frame/timeline['fps'], clock_scope=_CLOCK_SCOPE,
                             origin='decoded_formal_media'))
    return rows, dict(timeline_sha256=digest(timeline), time_base=time_base, fps=timeline['fps'],
                      frame_count=timeline['frame_count'], clock_scope=_CLOCK_SCOPE,
                      visual_selection_scope='sampled_frames_with_declared_state_windows_and_visual_change')

