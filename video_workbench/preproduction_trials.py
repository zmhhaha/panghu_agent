"""Offline candidate inventory. No source execution, production import or publishing."""
from __future__ import annotations

import argparse
import ast
from fractions import Fraction
import hashlib
import json
from pathlib import Path
import re
import subprocess
import wave

from agent_service.contracts import digest


_SHA = re.compile('[0-9a-f]{64}')
_GROUPS = (
    ('gpt-6.2-sol', 'recording-first-trial-20261213', ('sun-v2', 'river-v2')),
    ('gpt-6.3-astra', 'astra-films-20261213', ('sun', 'river')),
)
_LIBRARIES = {'PIL': 'pillow', 'numpy': 'numpy', 'skia': 'skia'}


def _check(ok, reason):
    if not ok:
        raise ValueError(reason)


def _sha(path):
    with path.open('rb') as file:
        return hashlib.file_digest(file, 'sha256').hexdigest()


def _probe(movie):
    response = subprocess.run([
        'ffprobe', '-v', 'error', '-protocol_whitelist', 'file', '-f', 'mov',
        '-count_frames', '-show_entries',
        'stream=codec_type,codec_name,width,height,avg_frame_rate,nb_read_frames,duration',
        '-of', 'json', str(movie.resolve()),
    ], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=90)
    streams = json.loads(response.stdout)['streams']
    video, = (s for s in streams if s['codec_type'] == 'video')
    audio, = (s for s in streams if s['codec_type'] == 'audio')
    _check((video['width'], video['height'], Fraction(video['avg_frame_rate']),
            video['codec_name'], audio['codec_name']) == (1280, 720, 24, 'h264', 'aac'), 'format mismatch')
    frames = int(video['nb_read_frames'])
    _check(frames and all(abs(Fraction(s['duration']) * 24 - frames) <= 1 for s in (video, audio)),
           'stream boundary mismatch')
    return frames


def inspect_candidate(folder, *, group, topic):
    """Hash a complete local trial without exposing file paths, text or identities."""
    folder = Path(folder)
    sources, imports = {}, set()
    for path in sorted(folder.glob('*.py')):
        raw = path.read_bytes()
        sources[path.name] = hashlib.sha256(raw).hexdigest()
        for node in ast.walk(ast.parse(raw)):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split('.')[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split('.')[0])
    libraries = sorted(name for key, name in _LIBRARIES.items() if key in imports)
    _check(libraries, 'missing drawing source')
    docs = {name: json.loads((folder / (name + '.json')).read_bytes())
            for name in ('technical', 'storyboard', 'timeline', 'narration')}
    technical, board, timeline = (docs[name] for name in ('technical', 'storyboard', 'timeline'))
    for doc, ref in ((technical, 'storyboard'), (board, 'timeline'), (timeline, 'narration')):
        field = ref + '_sha256'
        if field in doc:
            _check(doc[field] == digest(docs[ref]), ref + ' binding mismatch')
    movie, recording = folder / 'film.mp4', folder / 'original.wav'
    frames = _probe(movie)
    _check(technical['fps'] == 24 and technical['frames'] == frames
           and technical['duration_seconds'] * 24 == frames, 'plan duration mismatch')
    with wave.open(str(recording), 'rb') as wav:
        _check(wav.getnframes() * 24 == frames * wav.getframerate(), 'recording duration mismatch')
        audio_format = wav.getparams()[:3]
        full_pcm = hashlib.sha256(wav.readframes(wav.getnframes())).digest()

    cursor, windows, seen = 0, [], set()
    pcm = hashlib.sha256()
    for segment, shot, entry in zip(timeline['segments'], board['shots'], technical['shots'], strict=True):
        key = segment['segment_id']
        _check(key == shot['segment_id'] == entry['segment_id'] and shot['shot_id'] == entry['shot_id']
               and key not in seen and re.fullmatch('[a-zA-Z0-9_-]+', key), 'shot binding mismatch')
        seen.add(key)
        part = folder / key / 'audio.wav'
        _check(_sha(part) == segment['recording_sha256'], 'recording binding mismatch')
        length = segment['duration_seconds'] * 24
        with wave.open(str(part), 'rb') as wav:
            _check(wav.getparams()[:3] == audio_format and wav.getnframes() * 24 == length * wav.getframerate(),
                   'segment duration mismatch')
            pcm.update(wav.readframes(wav.getnframes()))
        start = entry['start_frame'] if 'start_frame' in entry else entry['start_seconds'] * 24
        end = entry['end_frame'] if 'end_frame' in entry else start + entry['duration_seconds'] * 24
        _check(start == cursor and end == start + length and int(end) == end and length > 0,
               'non-contiguous shot')
        cursor = int(end)
        windows.append(dict(start_frame=int(start), end_frame=cursor, shot_sha256=digest(shot),
                            plan_sha256=digest(entry), recording_sha256=segment['recording_sha256']))
    _check(cursor == frames, 'incomplete timeline')
    _check(pcm.digest() == full_pcm, 'recording samples mismatch')
    evidence = dict(source_sha256=digest(sources), plan_sha256=digest(technical), storyboard_sha256=digest(board),
                    timeline_sha256=digest(timeline), audio_sha256=_sha(recording), video_sha256=_sha(movie))
    return dict(candidate_sha256=digest(evidence), evidence=evidence, group_label=group, topic=topic,
                producer='python2d', imported_libraries=libraries, shots=windows, frames=frames, fps=24,
                width=1280, height=720, status='awaiting_approval', learning_authorized=False)


def inventory(root):
    rows = [inspect_candidate(Path(root) / folder / subdir, group=group, topic=topic)
            for group, folder, subdirs in _GROUPS for topic, subdir in zip(('sun', 'river'), subdirs)]
    _check(len({r['evidence']['video_sha256'] for r in rows}) == len(rows), 'duplicate movie')
    return dict(schema='video.preproduction-trials.v1', candidates=rows, comparison='observational_only',
                controlled_trials=0, eligible_for_publication=False)


def summarize_transfer(protocol, pairs, *, approved_protocol_sha256=None, trusted_reviews=()):
    """Summarize already verified records; authorization and review receipts come from the caller.

    This is not an approval endpoint. No result grants a release or starts an experiment.
    """
    result = dict(status='awaiting_approval', evaluated=0, improvements=0, eligible_for_publication=False)
    if not approved_protocol_sha256 or approved_protocol_sha256 != digest(protocol):
        return result
    _check(protocol['producer'] in ('manim', 'python2d') and protocol['kind'] in ('method', 'selection'),
           'invalid study')
    for key in ('candidate_sha256', 'method_sha256', 'policy_sha256'):
        _check(_SHA.fullmatch(protocol[key]), 'missing frozen evidence')
    holdouts = set(protocol['holdout_sha256'])
    _check(len(holdouts) >= 2 and len(holdouts) == len(protocol['holdout_sha256'])
           and protocol['training_sha256'] and not holdouts.intersection(protocol['training_sha256'])
           and all(_SHA.fullmatch(k) for k in holdouts.union(protocol['training_sha256'])), 'invalid holdouts')
    seen, videos = set(), set()
    result['status'] = 'insufficient_evidence'
    for pair in pairs:
        topic = pair['topic_sha256']
        _check(topic in holdouts and topic not in seen, 'unexpected holdout')
        seen.add(topic)
        if digest(pair) not in trusted_reviews or pair['protocol_sha256'] != approved_protocol_sha256:
            continue
        a, b = pair['control'], pair['treatment']
        fixed = ['model', 'audio_sha256', 'keyframes_sha256', 'runtime_sha256', 'budget_sha256']
        if protocol['kind'] == 'selection':
            fixed.extend(['storyboard_sha256', 'capabilities_sha256'])
            if not all(side.get('producer') and side.get('decision_sha256')
                       and _SHA.fullmatch(side['decision_sha256']) for side in (a, b)):
                continue
        elif a.get('producer') != protocol['producer'] or b.get('producer') != protocol['producer']:
            continue
        if any(not a.get(k) or a[k] != b.get(k) or (k.endswith('_sha256') and not _SHA.fullmatch(a[k]))
               for k in fixed):
            continue
        if ('method_sha256' not in a or a['method_sha256'] is not None
                or b.get('method_sha256') != protocol['method_sha256']
                or b.get('read') is not True or b.get('adopted') is not True or pair.get('blind') is not True):
            continue
        for side in (a, b):
            movie = side['video_sha256']
            _check(_SHA.fullmatch(movie) and movie not in videos, 'duplicate or invalid output')
            videos.add(movie)
        if not all(side.get(k) is True for side in (a, b)
                   for k in ('technical_passed', 'within_budget', 'consumed', 'visible', 'played_continuously')):
            continue
        if pair.get('critical_regression') is not False or pair.get('verdict') not in ('better', 'equal'):
            continue
        result['evaluated'] += 1
        result['improvements'] += pair['verdict'] == 'better'
    if result['evaluated'] == len(holdouts):
        result['status'] = 'pilot_threshold_met' if result['improvements'] else 'no_improvement'
    return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    report = inventory(args.root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf-8') as target:
        json.dump(report, target, indent=2)
        target.write('\n')
