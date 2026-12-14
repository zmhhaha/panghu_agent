"""Local CPU forced alignment with a fixed Mandarin Zipformer CTC release."""
from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path
import time
import unicodedata
import wave

from agent_service.contracts import ServiceError
from .alignment_lab import MAX_AUDIO_BYTES, inspect_recording, read_bounded, validate_report_path
from .motion import make_beats
from .word_alignment import build_word_alignment


MODEL = 'sherpa-onnx-zipformer-ctc-small-zh-int8-2025-07-16'
ASSETS = {
    'model.int8.onnx': (62_666_860, '32e5f17cc9a77d480f8d94bda97b7cc7a40965b6651b35385813f561a74129c8'),
    'bbpe.model': (255_180, '503204e0690eff065e30d0e01898c9ab06d0e6dc376a741eb6846198f95b2f82'),
    'tokens.txt': (13_366, '6fed8c6c248516f38e7faa19404b57413e8ce259f1cbc1fa4aebc86eac32fdfd'),
}
FRAME_HZ = 25
MAX_CTC_TOKENS = 1500


def _require(condition, code):
    if not condition:
        raise ServiceError(code, 422)


def _asset_paths(directory):
    assets = {}
    for name, (size, checksum) in ASSETS.items():
        path = Path(directory) / name
        _require(path.is_file() and not path.is_symlink() and path.stat().st_size == size,
                 'alignment_zipformer_asset_changed')
        with path.open('rb') as stream:
            _require(hashlib.file_digest(stream, 'sha256').hexdigest() == checksum,
                     'alignment_zipformer_asset_changed')
        assets[name] = path
    return assets


def _without_punctuation(text):
    return ' '.join(''.join(c for c in text if not unicodedata.category(c).startswith('P')).split())


def _alphabet():
    # Icefall byte-BPE uses NFKC-stable codepoints and preserves printable ASCII.
    # See https://github.com/k2-fsa/icefall/blob/master/icefall/byte_utils.py.
    points = [*range(256, 288), *range(32, 127),
              *(n for n in range(288, 423) if unicodedata.normalize('NFKC', chr(n)) == chr(n))]
    _require(len(points) == 256, 'alignment_zipformer_tokenizer_changed')
    return ''.join(map(chr, points))


def _tokens(spoken_text, tokenizer, token_ids, alphabet):
    model_text = _without_punctuation(spoken_text)
    # This Mandarin BBPE vocabulary marks a word start on each Han character.
    # Encoding a sentence as one word forces byte fragments through pauses.
    symbols = [''.join(alphabet[b] for b in c.encode('utf-8')) for c in model_text if not c.isspace()]
    _require(0 < len(symbols) <= MAX_CTC_TOKENS, 'alignment_zipformer_unknown_token')
    pieces = []
    for symbol in symbols:
        tokens = tokenizer.encode(symbol, out_type=str)
        _require(''.join(tokens).removeprefix('▁') == symbol, 'alignment_zipformer_tokenizer_changed_text')
        pieces.extend(tokens)
    _require(bool(pieces) and len(pieces) <= MAX_CTC_TOKENS
             and all(piece in token_ids and token_ids[piece] > 2 for piece in pieces),
             'alignment_zipformer_unknown_token')
    return [token_ids[piece] for piece in pieces], pieces


def _forced_path(log_probs, target):
    import numpy as np

    symbols = np.zeros(len(target) * 2 + 1, dtype=np.int64)
    symbols[1::2] = target
    scores = np.full(symbols.size, -np.inf)
    scores[0] = 0
    skipped = np.zeros(symbols.size, dtype=bool)
    skipped[2:] = (symbols[2:] != 0) & (symbols[2:] != symbols[:-2])
    links = np.empty((len(log_probs), len(symbols)), dtype=np.int8)
    for index, frame in enumerate(log_probs):
        paths = np.stack((scores, np.r_[-np.inf, scores[:-1]],
                          np.where(skipped, np.r_[-np.inf, -np.inf, scores[:-2]], -np.inf)))
        links[index] = np.argmax(paths, axis=0)
        scores = np.max(paths, axis=0) + frame[symbols]
    position = len(symbols) - 2 + int(scores[-1] > scores[-2])
    _require(np.isfinite(scores[position]), 'alignment_zipformer_no_ctc_path')
    starts = [None] * len(target)
    ends = [None] * len(target)
    chosen = []
    for index in range(len(log_probs) - 1, -1, -1):
        if position % 2:
            slot = position // 2
            starts[slot] = index
            if ends[slot] is None:
                ends[slot] = index + 1
            chosen.append(float(log_probs[index, target[slot]]))
        position -= int(links[index, position])
    _require(position == 0 and all(start is not None for start in starts), 'alignment_zipformer_no_ctc_path')
    return list(zip(starts, ends, strict=True)), chosen


def _backend_items(pieces, frame_spans, seconds, alphabet):
    inverse = {char: byte for byte, char in enumerate(alphabet)}
    pending = bytearray()
    first = None
    items = []
    for piece, (start, end) in zip(pieces, frame_spans, strict=True):
        if first is None:
            first = start
        pending.extend(inverse[char] for char in piece.replace('▁', ' '))
        try:
            decoded = pending.decode('utf-8').strip()
        except UnicodeDecodeError:
            continue
        if decoded:
            items.append(dict(text=decoded, start_time=first / FRAME_HZ, end_time=min(seconds, end / FRAME_HZ)))
        pending.clear()
        first = None
    _require(not pending, 'alignment_zipformer_tokenizer_changed_text')
    return items


def _edit_distance(expected, observed):
    costs = list(range(len(observed) + 1))
    for index, left in enumerate(expected, 1):
        updated = [index]
        for position, right in enumerate(observed, 1):
            updated.append(min(costs[position] + 1, updated[-1] + 1,
                               costs[position - 1] + (left != right)))
        costs = updated
    return costs[-1]


def _greedy_path(log_probs):
    import numpy as np

    best = np.argmax(log_probs, axis=1)
    boundaries = [0, *np.flatnonzero(best[1:] != best[:-1]) + 1, len(best)]
    return [(int(best[first]), int(first), int(last))
            for first, last in zip(boundaries, boundaries[1:]) if best[first] != 0]


def align(audio_path, spoken_text, model_directory, *, threads=2):
    """Return contract-validated, pending-review timing from local CTC emissions."""
    import numpy as np
    import onnxruntime as ort
    import sentencepiece
    import torch
    import torchaudio

    started = time.perf_counter()
    _require(type(threads) is int and threads in {1, 2}, 'alignment_zipformer_threads')
    recording = inspect_recording(audio_path)
    wav_data = read_bounded(audio_path, MAX_AUDIO_BYTES)
    _require(hashlib.sha256(wav_data).hexdigest() == recording['sha256'], 'alignment_lab_audio_changed')
    beats = make_beats(spoken_text, spoken_text)
    assets = _asset_paths(model_directory)
    token_ids = {piece: int(idx) for piece, idx in (row.rsplit(' ', 1)
                 for row in assets['tokens.txt'].read_text(encoding='utf-8').splitlines())}
    tokenizer = sentencepiece.SentencePieceProcessor(model_file=str(assets['bbpe.model']))
    alphabet = _alphabet()
    target, pieces = _tokens(spoken_text, tokenizer, token_ids, alphabet)
    torch.set_num_threads(threads)
    with wave.open(io.BytesIO(wav_data), 'rb') as wav:
        signal = np.frombuffer(wav.readframes(wav.getnframes()), dtype='<i2').astype(np.float32)
        signal = signal.reshape(-1, wav.getnchannels()).mean(axis=1) / 32768
    samples = torch.from_numpy(signal)
    if recording['sample_rate'] != 16000:
        samples = torchaudio.functional.resample(samples, recording['sample_rate'], 16000)
    features = torchaudio.compliance.kaldi.fbank(samples.unsqueeze(0), sample_frequency=16000,
        num_mel_bins=80, dither=0, high_freq=-400, snip_edges=False, energy_floor=0)
    options = ort.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    options.log_severity_level = 3
    session = ort.InferenceSession(str(assets['model.int8.onnx']), sess_options=options,
                                  providers=['CPUExecutionProvider'])
    inference_started = time.perf_counter()
    output, lengths = session.run(['log_probs', 'log_probs_len'],
        {'x': features.numpy()[None], 'x_lens': np.array([features.shape[0]], dtype=np.int64)})
    inference_seconds = time.perf_counter() - inference_started
    log_probs = output[0, :int(lengths[0])]
    _require(np.isfinite(log_probs).all() and 0 < len(log_probs) <= 60 * FRAME_HZ + 1
             and log_probs.shape[1] == len(token_ids), 'alignment_zipformer_output_invalid')
    greedy = _greedy_path(log_probs)
    inverse = {char: byte for byte, char in enumerate(alphabet)}
    symbols = {idx: piece for piece, idx in token_ids.items()}
    greedy_bytes = bytes(inverse[char] for token, _, _ in greedy if token > 2
        for char in symbols[token].replace('▁', ' ') if char in inverse)
    decoded = ''.join(greedy_bytes.decode('utf-8', errors='replace').split())
    normalized = ''.join(_without_punctuation(spoken_text).split())
    if decoded == normalized and all(token > 2 for token, _, _ in greedy):
        # An exact greedy path is already optimal among paths decoding to the script.
        # Preserve its segmentation rather than forcing a different valid BPE split.
        spans = [(first, last) for _, first, last in greedy]
        pieces = [symbols[token] for token, _, _ in greedy]
        chosen = [float(log_probs[index, token]) for token, first, last in greedy
                  for index in range(first, last)]
        path_method = 'exact_greedy_ctc'
    else:
        spans, chosen = _forced_path(log_probs, target)
        path_method = 'fixed_token_viterbi_ctc'
    items = _backend_items(pieces, spans, recording['duration_seconds'], alphabet)
    alignment = build_word_alignment(beats, recording['sha256'], recording['duration_seconds'], items,
        dict(kind='forced_alignment', provider='k2-fsa', model=MODEL, version=ASSETS['model.int8.onnx'][1]))
    _require(inspect_recording(audio_path) == recording and _asset_paths(model_directory) == assets,
             'alignment_zipformer_custody_changed')
    return dict(schema='video.alignment-zipformer-experiment.v1', recording=recording, beats=beats,
        alignment=alignment, backend_items=items,
        execution=dict(model=MODEL, assets={name: digest for name, (_, digest) in ASSETS.items()},
                       threads=threads, onnxruntime=ort.__version__, sentencepiece=sentencepiece.__version__,
                       torch=torch.__version__, torchaudio=torchaudio.__version__, cpu=True,
                       emission_frame_seconds=1 / FRAME_HZ, emission_frames=len(log_probs),
                       path_method=path_method, tokenizer_mode='character_bbpe_v1'),
        measurements=dict(inference_seconds=inference_seconds, elapsed_seconds=time.perf_counter() - started,
            greedy_character_error_rate=_edit_distance(normalized, decoded) / len(normalized),
            forced_mean_label_log_probability=float(np.mean(chosen))),
        human_timing_verified=False, production_state_modified=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for option in ('audio', 'spoken-text', 'model-directory', 'output'):
        parser.add_argument('--' + option, required=True)
    arguments = parser.parse_args()
    output = validate_report_path(arguments.output, input_paths=(arguments.audio, arguments.spoken_text))
    spoken = read_bounded(arguments.spoken_text, 40_000).decode('utf-8')
    report = align(arguments.audio, spoken, arguments.model_directory)
    with output.open('x', encoding='utf-8') as target:
        json.dump(report, target, ensure_ascii=False, indent=2, allow_nan=False)
        target.write('\n')


if __name__ == '__main__':
    main()
