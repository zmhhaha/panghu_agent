"""Bounded temporal measurements for learning libraries. No semantic or approval decisions."""
from __future__ import annotations

from array import array
from math import hypot, sqrt
from pathlib import Path
from statistics import median
import subprocess
import sys

from PIL import Image, ImageChops


FPS = 24
SIZE = (96, 54)
GRID = (16, 9)
NOISE = 8


def frame_delta(prev, current):
    """Return weighted change centroids, normalized to the image rectangle."""
    def small(im):
        return im.convert('RGB').resize(SIZE, Image.Resampling.BOX)
    delta = ImageChops.difference(small(prev), small(current))
    r, g, b = delta.split()
    peak = ImageChops.lighter(r, ImageChops.lighter(g, b))
    weights = peak.point([max(0, i - NOISE) for i in range(256)]).resize(
        GRID, Image.Resampling.BOX).tobytes()
    w, h = GRID
    total = sum(weights)
    scale = len(weights) * (255 - NOISE)

    def center(group):
        mass = sum(weights[i] for i in group)
        return dict(x=round(sum((i % w + .5) * weights[i] for i in group) / (mass * w), 3),
                    y=round(sum((i // w + .5) * weights[i] for i in group) / (mass * h), 3),
                    energy=round(mass / scale, 6))

    out = center(range(len(weights))) if total else dict(x=None, y=None, energy=0)
    active = {i for i, v in enumerate(weights) if v >= max(3, max(weights) * .12)}
    regions = []
    while active:
        group = [min(active)]
        active.remove(group[0])
        for i in group:
            for j in (i - w, i + w, i - 1, i + 1):
                if j in active and abs(i % w - j % w) <= 1:
                    active.remove(j)
                    group.append(j)
        regions.append(center(group))
    out['regions'] = sorted(regions, key=lambda region: -region['energy'])[:4]
    return out


def _distance(a, b):
    return hypot(a['x'] - b['x'], a['y'] - b['y'])


def _summarize(samples):
    """Describe pace, changes of focus and region coordination on the same frame clock."""
    events, curve, tracks = [], [], []
    threshold = max(.00012, median(s['energy'] for s in samples) * .08)
    previous, still, moving = [], 0, []
    for i, s in enumerate(samples):
        def mark(kind, **details):
            events.append(dict(t=s['t'], kind=kind, **details))
        energy = s['energy']
        if energy <= threshold:
            still += 1
            if still == 5:
                mark('hold', start=samples[i-4]['t'])
            previous, moving = [], []
            continue
        if still >= 3 or i == 0:
            mark('onset')
        still = 0
        neighbors = [a['energy'] for a in samples[max(0,i-3):i] + samples[i+1:i+4]]
        if neighbors and energy > max(.01, 5 * median(neighbors)):
            mark('abrupt_change', energy=energy)
        regions = s['regions']
        if len(regions) > 1 and len(previous) < 2:
            mark('multiple_regions', count=len(regions))
        if len(previous) > 1 and len(regions) == 1 and _distance(previous[0], previous[1]) < .35:
            mark('possible_overlap')
        if regions:
            point = regions[0]
            if moving and _distance(point, moving[-1]) > .28:
                mark('focus_shift', origin=[moving[-1]['x'], moving[-1]['y']], to=[point['x'], point['y']])
                moving = []
            moving.append(point)
            if len(moving) >= 5:
                a, b = moving[-5], moving[-3]
                if _distance(a, b) > .045 and _distance(b, point) > .045 and _distance(a, point) < .04:
                    mark('direction_reversal')
            # Pair nearby activity regions, not semantic object identities.
            if len(previous) >= 2 and len(regions) >= 2:
                a, b = previous[:2]
                c, d = regions[:2]
                if _distance(a,d) + _distance(b,c) < _distance(a,c) + _distance(b,d):
                    c, d = d, c
                if max(_distance(a,c), _distance(b,d)) < .2:
                    tracks.append(_distance(c,d) - _distance(a,b))
        previous = regions

    for i in range(0, len(samples), 6):
        block = samples[i:i+6]
        energy = sum(x['energy'] for x in block) / len(block)
        focus = max(block, key=lambda x: x['energy'])
        prev = curve[-1]['energy'] if curve else 0
        phase = ('hold' if energy <= threshold else 'build' if energy > 1.35*prev else
                 'release' if energy < .75*prev else 'sustain')
        curve.append(dict(t=block[0]['t'], energy=round(energy, 6), phase=phase,
                          focus=[focus['x'], focus['y']], regions=len(focus['regions'])))
    multi = sum(len(s['regions']) >= 2 for s in samples)
    return dict(curve=curve, events=events, coordination=dict(
        simultaneous_seconds=round(multi/FPS, 3), converging_frames=sum(v < -.01 for v in tracks),
        separating_frames=sum(v > .01 for v in tracks)))


def _sync(raw, samples):
    if not raw:
        return dict(status='no_audio')
    pcm = array('h')
    pcm.frombytes(raw)
    if sys.byteorder != 'little':
        pcm.byteswap()
    levels = [sqrt(sum(v*v for v in pcm[i:i+80]) / 80) / 32768 for i in range(0,len(pcm)-79,80)]
    if not levels or max(levels) < .002:
        return dict(status='silent')
    rises = [v - (levels[i-1] if i else 0) for i, v in enumerate(levels)]
    peaks = [s for i, s in enumerate(samples) if s['energy'] > .0002 and
             s['energy'] > (samples[i-1]['energy'] if i else 0) and
             s['energy'] == max(p['energy'] for p in samples[max(0,i-2):i+3])]
    matches = []
    for i, rise in enumerate(rises):
        if rise < max(.008, .15 * max(levels)) or rise != max(rises[max(0,i-5):i+6]):
            continue
        t = i / 100
        if matches and t - matches[-1]['audio'] < .08:
            continue
        near = min(peaks, key=lambda p: abs(p['t']-t), default=None)
        pair = dict(audio=t)
        if near and abs(near['t']-t) <= .35:
            pair.update(visual=near['t'], audio_minus_visual_ms=round((t-near['t'])*1000))
        matches.append(pair)
    return dict(status='measured', onsets=len(matches), aligned=sum('visual' in m for m in matches),
                matches=matches[:24], resolution_ms=round(1000/FPS))


def analyze_video(path, *, start=0.0, duration=10.0, audio=False):
    """Decode a verified local clip only. Audio stays in memory and is never published."""
    if not 0 <= start <= 86400 or not 0 < duration <= 60 or not Path(path).is_file():
        raise ValueError('learning_motion_input_unavailable')
    cmd = ['ffmpeg', '-nostdin', '-loglevel', 'error', '-xerror', '-threads', '1',
           '-protocol_whitelist', 'file,pipe', '-ss', str(start), '-i', str(path),
           '-t', str(duration), '-threads', '1']
    raw = subprocess.run(cmd + ['-map','0:v:0','-an','-vf','fps=24:start_time=0,scale=96:54:flags=area',
        '-pix_fmt','rgb24','-f','rawvideo','pipe:1'], capture_output=True, check=True, timeout=35).stdout
    stride = SIZE[0]*SIZE[1]*3
    if len(raw) < 2*stride or len(raw) % stride:
        raise ValueError('learning_motion_frames_incomplete')
    previous = Image.frombytes('RGB',SIZE,raw[:stride])
    samples = []
    for pos in range(stride,len(raw),stride):
        current = Image.frombytes('RGB',SIZE,raw[pos:pos+stride])
        samples.append(dict(t=round(pos/stride/FPS,4), **frame_delta(previous,current)))
        previous = current
    sync = dict(status='not_requested')
    if audio:
        result = subprocess.run(cmd + ['-map','0:a:0?', '-vn', '-af','aresample=8000:first_pts=0',
            '-ac','1','-ar','8000','-f','s16le','pipe:1'],capture_output=True,timeout=25)
        sync = _sync(result.stdout,samples) if not result.returncode else dict(
            status='no_audio' if b'does not contain any stream' in result.stderr else 'unavailable')
    return dict(schema='video.learning-motion.v1', start_seconds=start, fps=FPS,
                duration_seconds=round(len(raw)/stride/FPS,4), samples=samples,
                audio_sync=sync, **_summarize(samples), limitations=[
                    '变化中心是视线线索，无法识别真实眼动或对象身份。重叠、急变和反向事件须结合原片复核。',
                    '音频为响度起点与画面变化峰值的时间差，不判断音高、语义、意图或听感。'])


def motion_summary(path, **options):
    """Small advisory view for existing review inputs. Never promote a sample to a pass."""
    try:
        result = analyze_video(path, **options)
    except (OSError, subprocess.SubprocessError, ValueError):
        return dict(status='unavailable')
    samples = result.pop('samples')
    result['sample_count'] = len(samples)+1
    result['events_total'] = len(result['events'])
    result['events'] = result['events'][:36]
    step = max(1,(len(result['curve'])+47)//48)
    result['curve'] = result['curve'][::step]
    return dict(status='measured', **result)
