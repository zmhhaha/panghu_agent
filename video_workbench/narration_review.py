"""Recording-bound narration review and conservative sentence replacement."""
from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
import io
import json
import re
import threading
import wave

import numpy as np

from agent_service.contracts import ServiceError, digest
from .audio_store import narration_binding, narration_document
from .sound_reference_audio import _characters, _positions
from .speech import inspect_wav


_SENTENCES = re.compile(r'[^。！？!?\r\n]+[。！？!?]*')
_REPAIRABLE = {'long_pause', 'suspected_missing_suffix', 'quiet_impulse'}


def init_review_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS narration_reviews (
        audio_version_id TEXT PRIMARY KEY REFERENCES audio_versions(id) ON DELETE CASCADE,
        document TEXT NOT NULL)''')


def _load(db, version_id):
    row = db.execute('SELECT document FROM narration_reviews WHERE audio_version_id=?',
                     (version_id,)).fetchone()
    return json.loads(row[0]) if row else None


def _public(report):
    return {key: report[key] for key in ('duration_seconds', 'asr_available', 'issues')}


def _frames(data):
    with wave.open(io.BytesIO(data), 'rb') as wav:
        return wav.getparams(), wav.readframes(wav.getnframes())


def _safe_gap(samples, rate, pause, left, right):
    start, end = pause
    if not left <= start < end <= right + 0.04 or end - start > 1.5:
        return None
    offset = round(start * rate)
    quiet = samples[offset:round(end * rate)] == 0
    edges = np.flatnonzero(np.diff(quiet, prepend=False, append=False))
    threshold = round(rate * 0.04)
    matches = [(offset + int(a), offset + int(b)) for a, b in edges.reshape(-1, 2) if b - a >= threshold]
    return matches[0] if len(matches) == 1 else None


def _repairable_sentences(audio, text, evidence):
    if audio['origin'] != 'tts' or audio['sample_width'] != 2 or audio['channels'] != 1:
        return {}
    sentences = [item.strip() for item in _SENTENCES.findall(text) if _characters(item)]
    if not sentences:
        return {}
    rate, frames = audio['sample_rate'], audio['frame_count']
    if len(sentences) == 1:
        return {'0': dict(text=sentences[0], first=0, last=frames)}
    expected = _characters(text)
    if ''.join(map(_characters, sentences)) != expected:
        return {}
    timings = _positions(expected, evidence.get('timed_characters', []))
    _, pcm = _frames(audio['data'])
    samples = np.frombuffer(pcm, dtype='<i2')
    boundaries = [(0, 0)]
    index = 0
    for sentence in sentences[:-1]:
        index += len(_characters(sentence))
        if not all(key in timings for key in (index - 2, index - 1, index, index + 1)):
            boundaries.append(None)
            continue
        left, right = timings[index - 1], timings[index]
        candidates = [gap for pause in evidence.get('safe_pauses', [])
                      if (gap := _safe_gap(samples, rate, pause, left, right)) is not None]
        boundaries.append(candidates[0] if len(candidates) == 1 else None)
    boundaries.append((frames, frames))
    return {str(index): dict(text=text, first=left[1], last=right[0])
            for index, (text, left, right) in enumerate(zip(sentences, boundaries, boundaries[1:]))
            if left is not None and right is not None and right[0] - left[1] >= rate * 0.12}


def _attach_sentences(report, audio, spoken_text):
    sentences = _repairable_sentences(audio, spoken_text, report)
    for issue in report['issues']:
        issue['status'] = 'open'
        if issue['kind'] not in _REPAIRABLE:
            continue
        start = round(issue['start_seconds'] * audio['sample_rate'])
        end = round(issue['end_seconds'] * audio['sample_rate'])
        for sentence_id, sentence in sentences.items():
            if sentence['first'] <= start <= end <= sentence['last']:
                issue.update(sentence_id=sentence_id, sentence_text=sentence['text'])
                break
    return dict(_public(report), sentences=sentences)


def repair_input(db, project, scene_id, document, request):
    row = db.execute('SELECT document FROM audio_versions WHERE id=? AND project_id=? AND scene_id=?',
                     (request['audio_version_id'], project['id'], scene_id)).fetchone()
    if row is None:
        raise ServiceError('not_found', 404)
    audio = json.loads(row[0])
    if audio['input_sha256'] != narration_binding(document):
        raise ServiceError('audio_stale', 409)
    saved = _load(db, audio['id'])
    sentence_id = request['sentence_id']
    sentence = saved['sentences'].get(sentence_id) if saved else None
    if not sentence or not any(item.get('sentence_id') == sentence_id and item['status'] == 'confirmed'
                               for item in saved['issues']):
        raise ServiceError('narration_sentence_unavailable', 409)
    return dict(sentence, audio_version_id=audio['id'], sha256=audio['sha256'])


def splice_repair(source, generated, repair):
    if sha256(source).hexdigest() != repair['sha256']:
        raise ServiceError('speech_input_mismatch', 502)
    source_format, pcm = _frames(source)
    segment_format, segment = _frames(generated.data)
    if source_format[:3] != segment_format[:3] or source_format.sampwidth != 2 or source_format.nchannels != 1:
        raise ServiceError('narration_repair_format_mismatch', 422)
    first, last = repair['first'], repair['last']
    if not 0 <= first < last <= source_format.nframes:
        raise ServiceError('narration_sentence_unavailable', 409)
    if not first and last == source_format.nframes:
        return generated
    # Keep all nonzero samples, removing only the generated edge padding where
    # a measured silence already separates this sentence from its neighbours.
    active = np.flatnonzero(np.frombuffer(segment, dtype='<i2'))
    if not active.size:
        raise ServiceError('speech_invalid_audio', 502)
    lo = int(active[0]) * 2 if first else 0
    hi = (int(active[-1]) + 1) * 2 if last < source_format.nframes else len(segment)
    output = io.BytesIO()
    with wave.open(output, 'wb') as writer:
        writer.setparams(source_format)
        writer.writeframes(pcm[:first * 2] + segment[lo:hi] + pcm[last * 2:])
    data = output.getvalue()
    info = inspect_wav(data)
    return replace(generated, **vars(info), data=data, sha256=sha256(data).hexdigest())


class NarrationReview:
    def __init__(self, store, recognizer=None):
        self.store = store
        self.recognizer = recognizer
        self.capacity = threading.BoundedSemaphore(1)

    def analyze(self, owner, version_id):
        with self.store.transaction() as db:
            project, audio = self.store._owned_audio_version(db, owner, version_id)
            saved = _load(db, version_id)
            if saved is not None:
                return _public(saved)
            scene = self.store._scene(project, audio['scene_id'])
            current = narration_document(scene, self.store._project_speech_provider(project))
            if audio['input_sha256'] != narration_binding(current):
                raise ServiceError('audio_stale', 409)
        if not self.capacity.acquire(blocking=False):
            raise ServiceError('narration_review_busy', 429)
        try:
            from .narration_triage import analyze_narration

            report = analyze_narration(audio['data'], current['spoken_text'], self.recognizer)
            report = _attach_sentences(report, audio, current['spoken_text'])
            with self.store.transaction() as db:
                self.store._owned_audio_version(db, owner, version_id)
                db.execute('INSERT OR IGNORE INTO narration_reviews VALUES (?, ?)',
                           (version_id, json.dumps(report)))
                return _public(_load(db, version_id))
        finally:
            self.capacity.release()

    def mark(self, owner, version_id, issue_id, status):
        with self.store.transaction() as db:
            self.store._owned_audio_version(db, owner, version_id)
            report = _load(db, version_id)
            issue = next((item for item in report['issues'] if item['id'] == issue_id), None) if report else None
            if issue is None:
                raise ServiceError('not_found', 404)
            issue['status'] = status
            db.execute('UPDATE narration_reviews SET document=? WHERE audio_version_id=?',
                       (json.dumps(report), version_id))
            return _public(report)
