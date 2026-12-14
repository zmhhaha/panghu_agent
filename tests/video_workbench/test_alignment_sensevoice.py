"""Exercise the offline adapter without network access, ONNX weights or inference."""

import hashlib
import io
import wave

import pytest

from agent_service.contracts import ServiceError
from video_workbench import alignment_sensevoice as sv
from video_workbench.motion import make_beats
from video_workbench.word_alignment import build_word_alignment, resolve_word_anchor


VOCAB = ['<unk>', '<s>', '</s>', '上', '▁PDF', 'P', 'D', 'F', '下']


def emissions(ids, vocab=VOCAB):
    np = pytest.importorskip('numpy')
    output = np.full((1, len(ids) + 4, len(vocab)), -10.0)
    for i, token in enumerate([3, 3, 3, 3, *ids]):
        output[0, i, token] = 5.0
    return output


def test_ctc_prefix_is_not_audio_and_atomic_acronyms_keep_their_real_intervals():
    ids = [3, 0, 4, 4, 0, 8]
    text = '上 PDF，下'
    items, selected, _ = sv._decode(emissions(ids), 6, .34, VOCAB, text)
    assert selected == [('上', (0, 1)), ('▁PDF', (2, 4)), ('下', (5, 6))]
    assert items[2]['end_time'] == .34
    beats = make_beats(text, text)
    doc = build_word_alignment(beats, '1' * 64, .34, items,
        dict(kind='forced_alignment', provider='k2-fsa', model=sv.MODEL, version='fixture'))
    assert doc['review_status'] == 'pending'
    assert resolve_word_anchor(doc, beats, 2, 5)['start'] == .12
    with pytest.raises(ServiceError, match='word_anchor_unit_boundary_unsupported'):
        resolve_word_anchor(doc, beats, 2, 4)


def test_spelled_acronyms_use_labeled_frames_not_even_interpolation():
    items, _, _ = sv._decode(emissions([5, 0, 0, 6, 7]), 5, .3, VOCAB, 'PDF')
    assert [item['text'] for item in items] == list('PDF')
    assert [item['start_time'] for item in items] == [0., .18, .24]


def test_ambiguous_or_missing_paths_are_not_selected():
    vocab = VOCAB + ['▁P']
    logits = emissions([5], vocab)
    logits[0, 4, -1] = logits[0, 4, 5]
    with pytest.raises(ServiceError, match='ambiguous_path'):
        sv._decode(logits, 1, .06, vocab, 'P')
    with pytest.raises(ServiceError, match='no_path'):
        sv._decode(emissions([3, 3]), 2, .12, VOCAB, '上上')
    with pytest.raises(ServiceError, match='ambiguous_vocabulary'):
        sv._decode(logits, 1, .06, VOCAB + ['P'], 'P')
    with pytest.raises(ServiceError, match='ambiguous_path'):
        sv._decode(emissions([3, 3]) * 0, 2, .12, VOCAB, '上')


@pytest.mark.parametrize('text', ['pdf', 'P2', 'UP', '上+下', '未', '  。'])
def test_unrepresentable_inputs_are_rejected_not_normalized(text):
    with pytest.raises(ServiceError, match='unknown_token|invalid_text'):
        sv._targets(text, {word: i for i, word in enumerate(VOCAB)})


def test_rejects_non_finite_scores_and_invalid_frame_windows():
    logits = emissions([4, 4])
    for frames, seconds in [(0, .12), (1, .12), (2, .06)]:
        with pytest.raises(ServiceError, match='invalid_frames'):
            sv._decode(logits, frames, seconds, VOCAB, 'PDF')
    logits[0, 4, 4] = float('nan')
    with pytest.raises(ServiceError, match='invalid_frames'):
        sv._decode(logits, 2, .12, VOCAB, 'PDF')


def test_assets_are_checked_before_use(tmp_path, monkeypatch):
    payload = b'fixture'
    monkeypatch.setattr(sv, 'ASSETS', {'tokens.txt': (len(payload), hashlib.sha256(payload).hexdigest())})
    f = tmp_path / 'tokens.txt'
    f.write_bytes(payload)
    assert sv._asset(tmp_path, f.name) == payload
    for replacement in [b'short', b'changed']:
        f.write_bytes(replacement)
        with pytest.raises(ServiceError, match='asset_changed'):
            sv._asset(tmp_path, f.name)


@pytest.mark.parametrize('rate,channels', [(16000, 1), (24000, 1), (24000, 2)])
def test_resampling_keeps_original_clock_and_recording_identity(rate, channels):
    np = pytest.importorskip('numpy')
    pytest.importorskip('torchaudio')
    frames = rate // 2 + 1
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as wav:
        wav.setparams((channels, 2, rate, 0, 'NONE', 'not compressed'))
        wav.writeframes(np.full((frames, channels), 1000, dtype='<i2').tobytes())
    audio = buf.getvalue()
    original = dict(sha256=hashlib.sha256(audio).hexdigest(), sample_rate=rate, duration_seconds=frames / rate)
    recording = original.copy()
    converted = sv._model_samples(audio, recording)
    assert recording == original
    assert converted.numel() == (frames * 16000 + rate - 1) // rate
    assert float(converted[200]) == pytest.approx(1000, abs=3)
    with pytest.raises(ServiceError, match='audio_changed'):
        sv._model_samples(audio + b'changed', original)
    with pytest.raises(ServiceError, match='audio_changed'):
        sv._model_samples(audio, dict(original, duration_seconds=.5))
