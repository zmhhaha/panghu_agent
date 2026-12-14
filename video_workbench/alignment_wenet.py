"""Offline Mandarin character CTC. No interpolation or automatic model fallback."""
from __future__ import annotations

import hashlib
import io
from pathlib import Path
import time
import wave

from agent_service.contracts import ServiceError
from .alignment_lab import MAX_AUDIO_BYTES, inspect_recording, read_bounded
from .alignment_zipformer import _forced_path, _without_punctuation
from .motion import make_beats
from .word_alignment import build_word_alignment


MODEL = 'sherpa-onnx-wenetspeech-yue-u2pp-conformer-ctc-zh-en-cantonese-int8-2025-09-10'
ASSETS = {
    'model.int8.onnx': (134698500, '201bfd9e12ec4ac9ee3b23c5e071d9fa2381a8b21df317e2e08a170d6f1f55d3'),
    'tokens.txt': (85361, 'c7750677a1183606d2fd6f16d792e06e70d9843dba8a0c6e23a9dec78e06977a'),
}
FRAME_HZ = 25
SOURCE = dict(kind='forced_alignment', provider='k2-fsa', model=MODEL, version=ASSETS['model.int8.onnx'][1])


def _require(ok, reason):
    if not ok:
        raise ServiceError('alignment_wenet_' + reason, 422)


def _asset(directory, name):
    path = Path(directory) / name
    size, checksum = ASSETS[name]
    _require(not path.is_symlink() and path.is_file() and path.stat().st_size == size, 'asset_changed')
    data = read_bounded(path, size)
    _require(hashlib.sha256(data).hexdigest() == checksum, 'asset_changed')
    return data


def _decode(scores, vocab, spoken, seconds):
    import numpy as np

    _require(scores.ndim == 2 and 0 < len(scores) <= 1500 and scores.shape[1] == len(vocab)
             and np.isfinite(scores).all() and abs(len(scores) / FRAME_HZ - seconds) < .15,
             'invalid_frames')
    text = ''.join(_without_punctuation(spoken).split())
    _require(text and all('\u3400' <= c <= '\u9fff' and c in vocab for c in text), 'unknown_token')
    # CTC needs a separating blank for adjacent equal characters.
    _require(len(text) + sum(a == b for a, b in zip(text, text[1:])) <= len(scores), 'no_path')
    spans, _ = _forced_path(scores, [vocab[c] for c in text])
    return [dict(text=c, start_time=a / FRAME_HZ, end_time=min(b / FRAME_HZ, seconds))
            for c, (a, b) in zip(text, spans, strict=True)]


class MandarinAligner:
    """Reuse the same pinned CPU session across a bounded offline batch."""

    def __init__(self, directory):
        import onnxruntime as ort

        rows = _asset(directory, 'tokens.txt').decode('utf8').splitlines()
        self.vocab = {word: int(i) for word, i in (row.rsplit(' ', 1) for row in rows)}
        _require(self.vocab.get('<blank>') == 0 and set(self.vocab.values()) == set(range(8629)), 'vocab')
        options = ort.SessionOptions()
        options.intra_op_num_threads = 2
        options.inter_op_num_threads = 1
        self.session = ort.InferenceSession(_asset(directory, 'model.int8.onnx'), sess_options=options,
                                            providers=['CPUExecutionProvider'])
        _require(self.session.get_modelmeta().custom_metadata_map.get('subsampling_factor') == '4', 'model')

    def align(self, audio_path, spoken_text):
        import numpy as np
        import torch
        import torchaudio

        started = time.monotonic()
        rec = inspect_recording(audio_path)
        data = read_bounded(audio_path, MAX_AUDIO_BYTES)
        _require(hashlib.sha256(data).hexdigest() == rec['sha256'], 'audio_changed')
        _require(rec['channels'] == 1 and rec['sample_width'] == 2, 'unsupported_wav')
        beats = make_beats(spoken_text, spoken_text)
        with wave.open(io.BytesIO(data), 'rb') as wav:
            signal = torch.from_numpy(np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2').astype('float32'))
        if rec['sample_rate'] != 16000:
            signal = torchaudio.functional.resample(signal / 32768, rec['sample_rate'], 16000) * 32768
        features = torchaudio.compliance.kaldi.fbank(signal[None], num_mel_bins=80, dither=0,
            sample_frequency=16000, frame_length=25, frame_shift=10, snip_edges=True)
        before = time.monotonic()
        output, lengths = self.session.run(None, dict(x=features.numpy()[None],
            x_lens=np.array([len(features)], dtype=np.int64)))
        inference = time.monotonic() - before
        _require(output.ndim == 3 and output.shape[0] == 1 and lengths.shape == (1,)
                 and 0 < lengths[0] <= output.shape[1], 'invalid_frames')
        items = _decode(output[0, :int(lengths[0])], self.vocab, spoken_text, rec['duration_seconds'])
        alignment = build_word_alignment(beats, rec['sha256'], rec['duration_seconds'], items, SOURCE)
        return dict(recording=rec, beats=beats, backend_items=items, alignment=alignment,
                    inference_seconds=inference, elapsed_seconds=time.monotonic() - started)
