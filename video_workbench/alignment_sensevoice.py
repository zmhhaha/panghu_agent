"""Offline only: fixed SenseVoice int8 CTC for Mandarin with short Latin acronyms.

Requires local ONNX and vocabulary files. No download, automatic fallback, or
production registration. Forced-path timing is evidence for review, not proof
that the input text was pronounced correctly.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import itertools
import json
import math
from pathlib import Path
import re
import time
import unicodedata
import wave

from agent_service.contracts import ServiceError
from .alignment_lab import MAX_AUDIO_BYTES, inspect_recording, read_bounded, validate_report_path
from .alignment_zipformer import _forced_path, _greedy_path
from .motion import make_beats
from .word_alignment import build_word_alignment


MODEL = 'sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2025-09-09'
ASSETS = {
    'model.int8.onnx': (237115547, '12ca1a2ae7ecf3e0019ef2822307ee0b5cadc9196569e379b4c4026f8205276d'),
    'tokens.txt': (315894, 'f449eb28dc567533d7fa59be34e2abca8784f771850c78a47fb731a31429a1dc'),
}
FRAME_SECONDS = .06
PREFIX = 4
MAX_PATHS = 128
WORD_BREAK = '\u2581'


def _require(condition, reason):
    if not condition:
        raise ServiceError('alignment_sensevoice_' + reason, 422)


def _asset(directory, name):
    size, checksum = ASSETS[name]
    path = Path(directory) / name
    _require(path.is_file() and not path.is_symlink() and path.stat().st_size == size, 'asset_changed')
    data = read_bounded(path, size)
    _require(hashlib.sha256(data).hexdigest() == checksum, 'asset_changed')
    return data


def _targets(text, vocab):
    """Enumerate bounded, lossless whole-acronym or spelled-letter encodings."""
    groups = []
    count = 1
    for word in re.findall(r'[A-Za-z]+|[^A-Za-z]', text):
        if word.isspace() or unicodedata.category(word[0]).startswith('P'):
            continue
        if re.fullmatch(r'[A-Z]{1,8}', word):
            choices = [[prefix + c for prefix in ('', WORD_BREAK) if prefix + c in vocab]
                       for c in word]
            alternatives = list(itertools.product(*choices))
            if len(word) > 1:
                alternatives += [(s,) for s in (word, WORD_BREAK + word) if s in vocab]
        else:
            _require(re.fullmatch(r'[\u3400-\u9fff]', word) and word in vocab, 'unknown_token')
            alternatives = [(word,)]
        _require(alternatives, 'unknown_token')
        count *= len(alternatives)
        _require(count <= MAX_PATHS, 'path_limit')
        groups.append(alternatives)
    _require(groups and len(groups) <= 1000, 'invalid_text')
    return itertools.product(*groups)


def _decode(logits, frames, seconds, vocabulary, text):
    import numpy as np

    # The model prepends language, emotion, event and normalization tokens.
    _require(type(frames) is int and 0 < frames <= 1000 and logits.shape == (1, frames + PREFIX, len(vocabulary))
             and np.issubdtype(logits.dtype, np.floating) and np.isfinite(logits).all()
             and type(seconds) in (int, float) and math.isfinite(seconds)
             and (frames - 1) * FRAME_SECONDS < seconds <= frames * FRAME_SECONDS + .025, 'invalid_frames')
    scores = logits[0, PREFIX:].astype(np.float64)
    scores -= scores.max(axis=1, keepdims=True)
    _require(np.any(scores < 0), 'ambiguous_path')
    scores -= np.log(np.exp(scores).sum(axis=1, keepdims=True))
    _require(np.isfinite(scores).all(), 'invalid_frames')
    vocab = {word: i for i, word in enumerate(vocabulary) if i > 2}
    _require(len(vocabulary) == len(set(vocabulary)), 'ambiguous_vocabulary')
    best, second = -math.inf, -math.inf
    for pieces in _targets(text, vocab):
        words = list(itertools.chain.from_iterable(pieces))
        ids = [vocab[w] for w in words]
        if len(ids) + sum(a == b for a, b in zip(ids, ids[1:])) > frames:
            continue
        spans, _ = _forced_path(scores, ids)
        # Include blanks when comparing encodings of different token lengths.
        path = np.zeros(frames, dtype=int)
        for token, (start, end) in zip(ids, spans, strict=True):
            path[start:end] = token
        score = float(scores[np.arange(frames), path].sum())
        if score > best:
            second, best = best, score
            selected = list(zip(words, spans, strict=True))
        else:
            second = max(second, score)
    _require(math.isfinite(best), 'no_path')
    _require(not math.isclose(best, second, abs_tol=1e-8), 'ambiguous_path')
    items = [dict(text=word.removeprefix(WORD_BREAK), start_time=start * FRAME_SECONDS,
                  end_time=min(seconds, end * FRAME_SECONDS)) for word, (start, end) in selected]
    greedy = [(vocabulary[i], start, end) for i, start, end in _greedy_path(scores)]
    return items, selected, greedy


def _model_samples(audio, recording):
    """Only the model input is resampled. All timing remains relative to the source WAV."""
    import numpy as np
    import torch
    import torchaudio

    _require(hashlib.sha256(audio).hexdigest() == recording['sha256'], 'audio_changed')
    with wave.open(io.BytesIO(audio), 'rb') as wav:
        rate = wav.getframerate()
        _require(rate == recording['sample_rate'] and wav.getnframes() / rate == recording['duration_seconds'],
                 'audio_changed')
        pcm = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2').astype('float32')
        samples = torch.from_numpy(pcm.reshape(-1, wav.getnchannels()).mean(axis=1))
    if rate != 16000:
        # Zipformer uses normalized floats, while this release expects the PCM scale.
        samples = torchaudio.functional.resample(samples / 32768, rate, 16000) * 32768
    return samples


def align(audio_path, spoken_text, model_directory, *, threads=2):
    import numpy as np
    import onnxruntime as ort
    import torch
    import torchaudio

    started = time.monotonic()
    _require(type(threads) is int and threads in (1, 2), 'threads')
    recording = inspect_recording(audio_path)
    _require(recording['duration_seconds'] <= 60, 'unsupported_wav')
    beats = make_beats(spoken_text, spoken_text)
    torch.set_num_threads(threads)
    samples = _model_samples(read_bounded(audio_path, MAX_AUDIO_BYTES), recording)
    vocabulary = []
    for line in _asset(model_directory, 'tokens.txt').decode('utf-8').splitlines():
        word, index = line.rsplit(' ', 1)
        _require(int(index) == len(vocabulary), 'vocab_index')
        vocabulary.append(word)
    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(_asset(model_directory, 'model.int8.onnx'), sess_options=options,
                                   providers=['CPUExecutionProvider'])
    meta = session.get_modelmeta().custom_metadata_map
    _require(meta['normalize_samples'] == '0' and meta['lfr_window_size'] == '7'
             and meta['lfr_window_shift'] == '6' and int(meta['vocab_size']) == len(vocabulary), 'model')
    fbank = torchaudio.compliance.kaldi.fbank(samples[None], num_mel_bins=80,
        dither=0, sample_frequency=16000, window_type='hamming', frame_shift=10, frame_length=25)
    # Seven 10 ms windows, centered every sixth frame with replicated boundaries.
    indices = (np.arange(0, len(fbank), 6)[:, None] + np.arange(-3, 4)).clip(0, len(fbank) - 1)
    x = fbank.numpy()[indices].reshape(-1, 560)
    x = (x + np.fromstring(meta['neg_mean'], sep=',', dtype=np.float32)) * np.fromstring(
        meta['inv_stddev'], sep=',', dtype=np.float32)
    before = time.monotonic()
    logits, = session.run(['logits'], dict(x=x[None], x_length=np.array([len(x)], dtype=np.int32),
        language=np.array([int(meta['lang_zh'])], dtype=np.int32),
        text_norm=np.array([int(meta['without_itn'])], dtype=np.int32)))
    seconds = time.monotonic() - before
    items, selected, greedy = _decode(logits, len(x), recording['duration_seconds'], vocabulary, spoken_text)
    source = dict(kind='forced_alignment', provider='k2-fsa', model=MODEL, version=ASSETS['model.int8.onnx'][1])
    alignment = build_word_alignment(beats, recording['sha256'], recording['duration_seconds'], items, source)
    return dict(schema='video.alignment-sensevoice-experiment.v1', recording=recording, beats=beats,
        alignment=alignment, backend_items=items, selected=selected, greedy=greedy,
        execution=dict(model=MODEL, assets={name: value[1] for name, value in ASSETS.items()},
                       input_rate=recording['sample_rate'], model_rate=16000, model_samples=samples.numel(),
                       threads=threads, cpu=True, onnxruntime=ort.__version__, torch=torch.__version__,
                       torchaudio=torchaudio.__version__, emission_frame_seconds=FRAME_SECONDS,
                       emission_frames=len(x), path_method='forced_ctc', excluded_prefix=PREFIX),
        measurements=dict(inference_seconds=seconds, elapsed_seconds=time.monotonic() - started),
        human_timing_verified=False, production_state_modified=False)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('audio', 'spoken-text', 'model-directory', 'output'):
        parser.add_argument('--' + name, required=True)
    args = parser.parse_args()
    output = validate_report_path(args.output, input_paths=(args.audio, args.spoken_text))
    report = align(args.audio, read_bounded(args.spoken_text, 40000).decode('utf-8'), args.model_directory)
    with output.open('x', encoding='utf-8') as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
