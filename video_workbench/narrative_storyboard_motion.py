"""Silent, source-bound storyboard comparisons using consecutive frames."""
from __future__ import annotations

import hashlib
import io
import math
from statistics import median

from agent_service.contracts import digest
from .narrative_learning_media import _frame_evidence, source_check


MOTION_OPTIONS = ('movement', 'contrast', 'attention')
MOTION_PLANNING = (
    'For storyboard, also return "evidence_mode":"static" for still order or hold time, '
    '"movement" for action or internal editing within a shot, "contrast" for stillness versus action, '
    'or "attention" for transfer of the visual focus. For these three dynamic tests choose one '
    'continuous excerpt with actual visible activity, give "motion_start_seconds" within its bounds '
    'for up to six seconds of original video, and allow a single shot if enough. Do not assume audio.'
)
MOTION_SCOPE = (
    'Each supplied triptych shows the first, middle and last frames of one consecutive video slice, '
    'left to right. Slices are not detected cuts. Whole-window measurements compare adjacent visual '
    'frames. Positions are normalized image-change centroids (top left origin), never eye tracking, '
    'object identity, or proof of camera motion. Compare only order or relative playback duration '
    'of these intact silent slices. Look for actual stillness versus action, direction of visible '
    'change, handoffs and continuity. Reject a test which would need new motion, geometry or sound.'
)


class InsufficientMotion(Exception):
    """An unsuitable target can be retried on different material by the existing selector."""


def motion_request(plan, excerpt):
    mode = plan.get('evidence_mode')
    if mode not in MOTION_OPTIONS:
        return None
    first, end = excerpt[0]['start_seconds'], excerpt[-1]['end_seconds']
    start = plan.get('motion_start_seconds', first)
    source_check(type(start) in (int, float) and math.isfinite(start) and first <= start < end,
                 'narrative_validation_excerpt_invalid', 502)
    if end - start < 1:
        raise InsufficientMotion('选中的片段不足一秒，无法比较两段连续动作。')
    return mode, start, min(start + 6, end)


def _triptych(images):
    from PIL import Image
    width, height = images[0].size
    result = Image.new('RGB', (3 * width, height))
    for i, image in enumerate(images):
        result.paste(image, (i * width, 0))
    stream = io.BytesIO()
    result.save(stream, format='JPEG', quality=60)
    return stream.getvalue()


def _summarize(deltas, accumulated):
    # Suppress isolated transitions. A single hard cut must not count as a moving subject.
    active = [row for row in deltas if row['energy'] >= .003 and row['x'] is not None and row['y'] is not None]
    center = None
    if len(active) >= max(2, math.ceil(len(deltas) / 3)):
        center = [round(median(row[axis] for row in active), 4) for axis in ('x', 'y')]
    elif accumulated['energy'] >= .001:
        # Slow, localized changes (e.g. a water drop) barely move the whole-frame
        # average. Require repeated local change consistent with the longer baseline.
        nearby = [row for row in deltas if row['energy'] >= .0001
                  and math.hypot(row['x'] - accumulated['x'], row['y'] - accumulated['y']) < .15]
        if len(nearby) >= max(3, math.ceil(len(deltas) / 2)):
            center = [round(median(row[axis] for row in nearby), 4) for axis in ('x', 'y')]
    return dict(energy=round(median(row['energy'] for row in deltas), 6), center=center,
                endpoint_change=accumulated['energy'])


def motion_slices(source, request, frames):
    """Keep actual timestamps for replay. No interpolated positions or synthesized movement."""
    from PIL import Image
    from .learning_motion import frame_delta
    mode, start, end = request
    if len(frames) < 8 or frames[0][0] - start > .2 or end - frames[-1][0] > .2:
        raise InsufficientMotion('原片连续画面不足，无法还原所选动作。')
    if any(not 0 < b[0]-a[0] <= .2 for a,b in zip(frames, frames[1:])):
        raise InsufficientMotion('原片时间戳存在间断，无法验证镜头内部的运动。')
    count = min(8, len(frames) // 4, max(2, round((end - start) / .75)))
    images, deltas = [], []
    for _, raw in frames:
        with Image.open(io.BytesIO(raw)) as image:
            images.append(image.convert('RGB'))
        if len(images) > 1:
            deltas.append(frame_delta(images[-2], images[-1]))
    # Real time boundaries keep variable-rate sources aligned.
    cuts = [next(i for i,(t,_) in enumerate(frames) if t >= start + (end-start)*k/count)
            for k in range(1, count)]
    edges = [0, *cuts, len(frames)]
    slices, previews = [], {}
    for n, (lo, hi) in enumerate(zip(edges, edges[1:]), 1):
        if hi - lo < 3:
            raise InsufficientMotion('镜头中缺少连续的原始帧。')
        key = f'beat-{n}'
        left, right = frames[lo][0], frames[hi][0] if hi < len(frames) else end
        samples = [lo, (lo+hi-1)//2, hi-1]
        strip = _triptych([images[i] for i in samples])
        evidence = _frame_evidence(key, frames[samples[1]][0], strip)
        slices.append(dict(evidence, start_seconds=left, end_seconds=right,
            motion=dict(source_start=left, source_end=right, frame_count=hi-lo,
                        strip_times=[frames[i][0] for i in samples],
                        **_summarize(deltas[lo:hi-1], frame_delta(images[lo], images[hi-1])))))
        # Store a single bounded preview pool shared by A and B. Show measured frames only.
        preview = []
        for i in range(lo, hi):
            if preview and frames[i][0] - preview[-1]['evidence_time'] < .10 and i != hi-1:
                continue
            stream = io.BytesIO()
            images[i].save(stream, format='JPEG', quality=60)
            preview.append(_frame_evidence(f'{key}-{i}', frames[i][0], stream.getvalue()))
        previews[key] = preview
    centers = [row['motion']['center'] for row in slices if row['motion']['center']]
    energies = [row['motion']['energy'] for row in slices]
    if not centers:
        raise InsufficientMotion('所选原片没有持续的可测画面变化，无法检验镜头内部动作。')
    if mode == 'attention' and not any(math.dist(a,b) >= .12 for a,b in zip(centers, centers[1:])):
        raise InsufficientMotion('画面变化重心没有明显转移，不能用这段素材检验视线交接。')
    if mode == 'contrast' and min(energies) > min(.002, max(energies) / 4):
        raise InsufficientMotion('片段没有同时呈现停顿和连续动作，无法检验动静反差。')
    identity = digest([dict(time=t, sha256=hashlib.sha256(raw).hexdigest()) for t,raw in frames])
    return slices, dict(schema='video.storyboard-motion.v1', mode=mode, analyzed_frames=len(frames),
                        source_snapshot_sha256=source['source_snapshot_sha256'], sequence_sha256=identity,
                        start_seconds=frames[0][0], end_seconds=end, previews=previews)


def handoffs(shots):
    """Changes in the center of activity between adjacent beats, when both are active."""
    result = []
    for left, right in zip(shots, shots[1:]):
        a, b = left['motion']['center'], right['motion']['center']
        result.append(dict(left=left['id'], right=right['id'], at_seconds=right['start_seconds'],
                           from_center=a, to_center=b,
                           shift=round(math.dist(a, b), 4) if a and b else None))
    return result
