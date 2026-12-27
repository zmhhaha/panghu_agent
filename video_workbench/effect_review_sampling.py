"""Additional still-image evidence for the methods-first effect lab only.

Use the sealed candidate MP4, never a new render. The review gateway retains
the selected images through the same prepare_input_frames path as round one.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from agent_service.contracts import ServiceError, canonical_bytes
from agent_service.profiles.video_animation_review import MAX_IMAGE_BYTES
from .formal_timeline_sampling import _presentation_clock, _run, _visual_signal
from .visual_sampling import local_change_score, require, select_indices


FPS = 24
SIDE_LIMIT = 12
_TOTAL_LIMIT = 32 * 1024 * 1024
_TIME = re.compile(
    r'(?<![\w.])(?P<a>\d{1,3}(?:\.\d{1,6})?)\s*'
    r'(?:(?:(?:秒|seconds?|s)\s*)?(?:[-–—~～至到]|to)\s*(?P<b>\d{1,3}(?:\.\d{1,6})?)\s*)?'
    r'(?:秒|seconds?\b|s\b)', re.I | re.ASCII)
_REF = re.compile(r'(?<![a-z0-9_])([bc]\d{1,2})(?![a-z0-9_])', re.I)
_LIMIT = ('Additional stills from the same encoded media. Original IDs retain their first-review '
          'times. Reassess all criteria. No continuous playback, audio or 3D clearance is verified.')


def _review_notes(document, opinion):
    criteria = {item['id']: item for item in document['criteria']}
    passed, gaps = [], []
    for result in opinion['criteria_results']:
        goal = criteria.get(result['criterion_id'])
        require(goal, 'effect_review_parent_changed', 409)
        if result['status'] not in ('passed', 'insufficient_evidence'):
            return None
        if result['status'] == 'passed':
            passed.append(result['evidence'])
        elif result['status'] == 'insufficient_evidence' and not (
                goal.get('requires_audio') or goal.get('requires_motion')):
            gaps.append(result['evidence'])
    if not gaps:
        return None
    return passed, [opinion.get('summary', ''), *opinion.get('remaining_issues', ())], gaps


def _at(text, count):
    for match in _TIME.finditer(text):
        start = round(float(match['a']) * FPS)
        end = round(float(match['b']) * FPS) if match['b'] else start
        if 0 <= start <= end < count:
            yield start
            if start != end:
                yield end


def _plan(count, previous, notes, peaks):
    """Keep successful evidence in view and fill holes between cited stills."""
    passed, highlights, gaps = notes
    old = {row['frame_id']: index for index, row in previous.items()}

    def refs(text):
        return list(dict.fromkeys(old[m.lower()] for m in _REF.findall(text) if m.lower() in old))

    keep = {min(previous), max(previous)}
    for line in passed:
        keep.update(refs(line))
    if len(keep) >= SIDE_LIMIT:
        return sorted(previous), []

    def targets(lines):
        # A pair of timestamps or frame mentions brackets an unobserved interval.
        # Take one target per note so long frame lists cannot crowd out other gaps.
        for line in lines:
            cited = refs(line)
            times = list(_at(line, count))
            points = times if len(times) > 1 or len(cited) < 2 else cited
            points = points or cited
            if points:
                start, end = points[0], points[min(1, len(points) - 1)]
                yield (start + end) // 2, max(1, min(FPS // 4, abs(end - start) // 4))

    main = list(targets(highlights))
    criteria = list(targets(gaps))
    if not (main or criteria or peaks):
        return sorted(previous), []
    center, step = (main or criteria or [(peaks[0], 1)])[0]
    for index in sorted(previous, key=lambda i: abs(i - center))[:2]:
        if len(keep) < 5:
            keep.add(index)
    # Sample on both sides of a precise time or at quartiles of a bracket.
    # Include a large change and separate intervals for other criteria.
    other = [index for index, _ in criteria + main[1:]]
    priority = ([center, center-step, center+step] + peaks[:1] + other +
                peaks[1:] + [i + n for i in other + peaks for n in (-1, 1)])
    indices = [i for i in dict.fromkeys(priority) if 0 <= i < count and i not in previous]
    return sorted(keep), indices[:SIDE_LIMIT - len(keep)]


def _decode(path, count, wanted, check):
    """Match all decoded PTS to the clock before accepting explicit frame numbers."""
    indices = select_indices('explicit', count, len(wanted), indices=sorted(wanted))
    selector = '+'.join(r'eq(n\,%d)' % i for i in indices)
    _run(['ffmpeg', '-v', 'error', '-nostdin', '-protocol_whitelist', 'file,pipe',
          '-threads', '1', '-i', str(path), '-map', '0:v:0', '-an',
          '-vf', f'select={selector}', '-filter_threads', '1', '-fps_mode', 'passthrough',
          '-q:v', '3', '-threads', '1', '-start_number', '0', str(path.parent / '%03d.jpg')],
         check, output_limit=1024)
    files = sorted(path.parent.glob('*.jpg'))
    require(len(files) == len(indices), 'effect_review_frame_count_changed', 409)
    require(all(0 < p.stat().st_size <= MAX_IMAGE_BYTES for p in files),
            'effect_review_frame_too_large', 413)
    return {i: p.read_bytes() for i, p in zip(indices, files)}


def _additional(media, count, previous, notes, check):
    with TemporaryDirectory(prefix='effect-review-') as temp:
        path = Path(temp) / 'source.mp4'
        path.write_bytes(media)
        _presentation_clock(path, dict(fps=FPS, frame_count=count), 'ffprobe', check)
        signal = _visual_signal(path, count, 'ffmpeg', check)
        samples = sorted(signal)
        pairs = zip(samples, samples[1:])
        ranked = sorted(((local_change_score(signal[a], signal[b]), (a+b)//2)
                         for a, b in pairs), reverse=True)
        peaks = []
        for score, center in ranked:
            if score <= 0 or len(peaks) == 4:
                break
            if all(abs(center - old) >= FPS // 2 for old in peaks):
                peaks.append(center)
        keep, requested = _plan(count, previous, notes, peaks)
        if not requested:
            return list(previous), {}
        # Re-decode the original grid for like-for-like comparison. Re-encoding
        # a native JPEG alone must not count as a new visual observation.
        decoded = _decode(path, count, set(previous).union(requested), check)
        seen = {decoded[i] for i in previous}
        extra = {}
        for i in requested:
            if decoded[i] not in seen:
                extra[i] = decoded[i]
                seen.add(decoded[i])
        return keep, extra


def _side(service, owner, run, candidate, original, notes, prefix, check):
    media = candidate['media']
    count = round(media['duration_seconds'] * FPS)
    require(candidate['technical']['status'] == 'passed' and 0 < count <= 60 * FPS,
            'effect_review_candidate_invalid', 409)
    previous = {round(frame['timestamp_seconds'] * FPS): frame for frame in original}
    require(0 < len(previous) == len(original) <= SIDE_LIMIT and all(
        0 <= index < count and abs(row['timestamp_seconds'] * FPS - index) < .001
        and row['media_sha256'] == media['sha256']
        for index, row in previous.items()), 'effect_review_parent_changed', 409)
    raw, _ = service.artifact(owner, run['id'], candidate['id'], 'media')
    require(hashlib.sha256(raw).hexdigest() == media['sha256'], 'animation_method_media_changed', 409)
    keep, extra = _additional(raw, count, previous, notes, check)
    if not extra:
        return original, {}
    selected = {index: previous[index] for index in keep}
    files = {}
    for index, image in extra.items():
        checksum = hashlib.sha256(image).hexdigest()
        frame_id = f'{prefix}-extra-{index}'
        selected[index] = dict(frame_id=frame_id, file_name=f'frame-{frame_id}.jpg',
                               candidate_id=candidate['id'], timestamp_seconds=index / FPS,
                               sha256=checksum, media_sha256=media['sha256'])
        files[checksum] = image
    return [selected[i] for i in sorted(selected)], files


def supplemental_review_document(service, owner, run, parent_operation):
    """Build one review input or return None when more stills cannot help."""
    document = deepcopy(parent_operation['input'])
    notes = _review_notes(document, parent_operation['result']['review'])
    if not notes:
        return None

    def check():
        if service.clock() >= run['deadline_at']:
            raise ServiceError('effect_review_sampling_deadline', 409)

    check()
    comparison = document['comparison']
    observation = document['observation']
    require(observation['motion_observed'] is False and observation['audio_observed'] is False,
            'effect_review_parent_changed', 409)
    candidates = {row['id']: row for row in run['candidates']}
    base = run['frozen'].get('base_candidate') or run.get('retry_base_candidate')
    for retained in (base, run['frozen'].get('review_baseline')):
        if retained:
            candidates.setdefault(retained['id'], retained)
    from .effect_criterion_frames import criterion_times
    if (run['frozen'].get('review_origin') and criterion_times(document['criteria'])
            and comparison['baseline_candidate_id'] is None):
        candidate = candidates[comparison['candidate_id']]
        selected, images, _ = service._review_frames(owner, run, None, candidate, document['criteria'])
        old = {(f['timestamp_seconds'], f['sha256']) for f in observation['frames']}
        if all((f['timestamp_seconds'], f['sha256']) in old for f in selected):
            return None
        generated = {f['sha256']:images[f['file_name']] for f in selected}
    else:
        selected, generated = [], {}
        for prefix, key in [('b', 'baseline_candidate_id'), ('c', 'candidate_id')]:
            candidate_id = comparison[key]
            if candidate_id is None:
                continue
            require(candidate_id in candidates, 'animation_method_candidate_not_found', 404)
            original = [row for row in observation['frames'] if row['candidate_id'] == candidate_id]
            frames, files = _side(service, owner, run, candidates[candidate_id], original, notes, prefix, check)
            if prefix == 'c' and not files:
                return None
            selected.extend(frames)
            generated.update(files)
    observation['frames'] = selected
    observation['limitations'].append(_LIMIT)
    service._protocol(run).validate_input(document)
    folder = service.root / 'frame-inputs'
    total = len(canonical_bytes(document))
    inputs = {}
    for frame in selected:
        check()
        checksum = frame['sha256']
        image = generated.get(checksum)
        path = folder / checksum
        if path.exists():
            require(not path.is_symlink() and path.is_file() and path.stat().st_size <= MAX_IMAGE_BYTES,
                    'animation_method_frame_changed', 409)
            image = path.read_bytes()
        require(image and hashlib.sha256(image).hexdigest() == checksum, 'animation_method_frame_changed', 409)
        inputs[frame['file_name']] = image
        total += len(image)
        if total > _TOTAL_LIMIT:
            return None
    # A supplement may mix retained and new stills. Bound the entire event
    # after checking the originals, without rewriting the parent evidence.
    from .effect_review_payload import fit_review_payload
    document, packed = fit_review_payload(document, inputs)
    check()
    service._protocol(run).validate_input(document)
    generated = {f['sha256']: packed[f['file_name']] for f in document['observation']['frames']}
    # Keep a concurrent retry from reading a half-written frame.
    with TemporaryDirectory(dir=folder) as staging:
        for checksum, raw in generated.items():
            target = folder / checksum
            if target.exists() or target.is_symlink():
                require(not target.is_symlink() and target.is_file()
                        and target.stat().st_size == len(raw) and target.read_bytes() == raw,
                        'animation_method_frame_changed', 409)
            else:
                temp = Path(staging) / checksum
                temp.write_bytes(raw)
                temp.replace(target)
    return document
