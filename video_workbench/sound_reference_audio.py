"""Transcribe and compare a saved reference excerpt and a same-text synthesis locally."""

import codecs
from difflib import SequenceMatcher
import math
from pathlib import Path
import re
import subprocess
import threading
import unicodedata

import numpy as np

from agent_service.contracts import ServiceError
from .alignment_zipformer import _alphabet
from .narrative_learning_media import ASR_WINDOW_SECONDS
from .speech import inspect_wav


_RATE = 16000
_ANALYSIS_LIMIT = 120
_FRAME = _RATE // 100
_MAX_POINTS = 8
_SENTENCES = re.compile(r'[，。！？；：、,.!?;:\r\n]+')


def _characters(text):
    return ''.join(char for char in unicodedata.normalize('NFKC', text).lower() if char.isalnum())


def _pcm(source, *, offset_seconds=0, duration_seconds=None):
    data = source if isinstance(source, bytes) else None
    command = ['ffmpeg', '-nostdin', '-v', 'error', '-threads', '1', '-protocol_whitelist', 'file,pipe',
               '-i', 'pipe:0' if data is not None else str(Path(source))]
    if duration_seconds is not None:
        command.extend(['-ss', f'{offset_seconds:.6f}', '-t', f'{duration_seconds:.6f}'])
    command.extend(['-map', '0:a:0', '-vn', '-sn', '-dn', '-ar', str(_RATE), '-ac', '1', '-f', 's16le', 'pipe:1'])
    try:
        result = subprocess.run(command, input=data, capture_output=True, check=True, timeout=25)
    except (OSError, subprocess.SubprocessError) as error:
        raise ServiceError('sound_reference_audio_unavailable', 422) from error
    return np.frombuffer(result.stdout, dtype='<i2')


def _low_spans(samples):
    whole = len(samples) // _FRAME * _FRAME
    values = samples[:whole].reshape(-1, _FRAME).astype(float) / 32768
    rms = np.sqrt(np.mean(values ** 2, axis=1))
    quiet = rms < 10 ** (-45 / 20)
    transitions = np.flatnonzero(np.diff(quiet, prepend=False, append=False))
    return [(left / 100, right / 100) for left, right in transitions.reshape(-1, 2)
            if left > 0 and right < len(rms) and right - left >= 12]


def _positions(text, timed):
    if not text or not timed:
        return {}
    observed = ''.join(char for char, _time in timed)
    matcher = SequenceMatcher(None, text, observed, autojunk=False)
    if matcher.ratio() < 0.78:
        return {}
    return {left + index: timed[right + index][1] for left, right, size in matcher.get_matching_blocks()
            for index in range(size)}


def _timed_characters(tokens, timestamps, duration, offset):
    if len(tokens) != len(timestamps):
        return []
    alphabet = {char: byte for byte, char in enumerate(_alphabet())}
    decoder = codecs.getincrementaldecoder('utf-8')()
    timed = []
    try:
        for token, sec in zip(tokens, timestamps, strict=True):
            if not math.isfinite(sec) or not 0 <= sec < duration:
                return []
            if token == '<unk>':
                decoder.reset()
                continue
            for piece in token.replace('▁', ' '):
                if not decoder.getstate()[0]:
                    at = offset + sec
                character = decoder.decode(bytes((alphabet[piece],)))
                if character:
                    timed.extend((char, at) for char in _characters(character))
        decoder.decode(b'', final=True)
    except (KeyError, TypeError, UnicodeError):
        return []
    return timed


def _gap_ms(spans, start, end):
    return round(1000 * max((max(0, min(end, right) - max(start, left))
                            for left, right in spans if start < right and end > left), default=0))


def _point(kind, anchor, source, speech, source_ms, speech_ms):
    return dict(kind=kind, anchor=anchor, source_seconds=round(max(0, source - 0.35), 3),
                speech_seconds=round(max(0, speech - 0.35), 3),
                source_duration_ms=source_ms, speech_duration_ms=speech_ms)


def _differences(text, source, speech, source_spans, speech_spans):
    expected = _characters(text)
    left = _positions(expected, source)
    right = _positions(expected, speech)
    common = left.keys() & right.keys()
    if not expected or len(common) / len(expected) < 0.7:
        return None
    points = []
    for boundary in range(2, len(expected) - 1):
        if not all(index in common for index in range(boundary - 2, boundary + 2)):
            continue
        start = boundary - 1
        source_ms = _gap_ms(source_spans, left[start], left[boundary])
        speech_ms = _gap_ms(speech_spans, right[start], right[boundary])
        if abs(source_ms - speech_ms) >= 180:
            anchor = f'{expected[max(0, boundary - 8):boundary]}｜{expected[boundary:boundary + 8]}'
            points.append(_point('pause', anchor, left[start], right[start], source_ms, speech_ms))

    start = 0
    for clause in _SENTENCES.split(text):
        clause = _characters(clause)
        end = start + len(clause)
        for first in range(start, end, 18):
            last = min(first + 17, end - 1)
            if last - first < 5 or first not in common or last not in common:
                continue
            source_ms = round(1000 * (left[last] - left[first]))
            speech_ms = round(1000 * (right[last] - right[first]))
            if min(source_ms, speech_ms) > 0 and abs(source_ms - speech_ms) >= max(350, source_ms * 0.2):
                points.append(_point('pace', expected[first:last + 1], left[first], right[first], source_ms, speech_ms))
        start = end
    points.sort(key=lambda point: abs(point['source_duration_ms'] - point['speech_duration_ms']), reverse=True)
    return points[:_MAX_POINTS]


class SoundReferenceAudio:
    def __init__(self, recognizer=None):
        self.recognizer = recognizer
        self._backend = None
        self._lock = threading.Lock()

    @property
    def transcript_available(self):
        return self.recognizer is not None

    def _recognize(self, samples):
        if not self.transcript_available:
            return '', []
        parts, timed = [], []
        step = ASR_WINDOW_SECONDS * _RATE
        with self._lock:
            if self._backend is None:
                self._backend = self.recognizer._recognizer()
            for offset in range(0, len(samples), step):
                chunk = samples[offset:offset + step]
                stream = self._backend.create_stream()
                stream.accept_waveform(_RATE, chunk.astype(np.float32) / 32768)
                self._backend.decode_stream(stream)
                result = stream.result
                text = result.text.replace('<unk>', '［听不清］').strip()
                if not text.replace('［听不清］', '').strip():
                    continue
                parts.append(text)
                tokens = getattr(result, 'tokens', ())
                timestamps = getattr(result, 'timestamps', ())
                chunk_timing = _timed_characters(tokens, timestamps, len(chunk) / _RATE, offset / _RATE)
                observed = ''.join(char for char, _time in chunk_timing)
                recognized = _characters(text.replace('［听不清］', ''))
                if observed == recognized and all(a[1] <= b[1] for a, b in zip(chunk_timing, chunk_timing[1:])):
                    timed.extend(chunk_timing)
        return '\n'.join(parts), timed

    def transcript(self, source_path, *, offset_seconds, duration_seconds):
        if not self.transcript_available:
            return ''
        samples = _pcm(source_path, offset_seconds=offset_seconds, duration_seconds=duration_seconds)
        return self._recognize(samples)[0]

    def compare(self, source_path, speech_wav, *, offset_seconds, duration_seconds, text):
        speech_duration = inspect_wav(speech_wav).duration_seconds
        source = _pcm(source_path, offset_seconds=offset_seconds, duration_seconds=duration_seconds)
        result = dict(state='timing_only', source_duration_seconds=len(source) / _RATE,
                      speech_duration_seconds=speech_duration, points=[])
        if speech_duration > _ANALYSIS_LIMIT:
            return result

        speech = _pcm(speech_wav)
        source_gaps, speech_gaps = _low_spans(source), _low_spans(speech)
        for field, spans in (('source_pauses', source_gaps), ('speech_pauses', speech_gaps)):
            result[field] = [dict(start_seconds=left, end_seconds=right) for left, right in
                             sorted(spans, key=lambda span: span[1] - span[0], reverse=True)[:_MAX_POINTS]]
        try:
            points = _differences(text, self._recognize(source)[1], self._recognize(speech)[1],
                                  source_gaps, speech_gaps)
        except (RuntimeError, OSError, ServiceError):
            points = None
        if points is not None:
            result.update(state='aligned', points=points)
        return result
