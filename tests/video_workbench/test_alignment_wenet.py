"""Mandarin CTC regressions using small frame fixtures, not measured audio."""
import pytest
from agent_service.contracts import ServiceError
from video_workbench.alignment_wenet import _asset, _decode

np = pytest.importorskip('numpy')
VOCAB = {'<blank>': 0, '片': 1, '刻': 2, '二': 3, '百': 4}


def frames(n=150):
    scores = np.full((n, len(VOCAB)), -15.)
    scores[:, 0] = 0
    return scores


def test_pause_keeps_the_first_real_emission_after_silence():
    scores = frames()
    for index, symbol in [(5, 1), (12, 2), (130, 1), (136, 2)]:
        scores[index, [0, symbol]] = [-15, 0]
    result = _decode(scores, VOCAB, '片刻。片刻', 6)
    assert [row['start_time'] for row in result] == [.2, .48, 5.2, 5.44]
    assert result[2]['end_time'] == 5.24


def test_number_with_repeated_digits_uses_distinct_ctc_frames():
    scores = frames()
    for index, symbol in [(39, 3), (43, 4), (48, 3), (57, 3)]:
        scores[index, [0, symbol]] = [-15, 0]
    result = _decode(scores, VOCAB, '二百二二', 6)
    assert [row['start_time'] for row in result] == [1.56, 1.72, 1.92, 2.28]
    with pytest.raises(ServiceError, match='no_path'):
        _decode(frames(2), VOCAB, '二二', .1)


@pytest.mark.parametrize('text', ['。', '片刻USB', '二百三', '200'])
def test_missing_tokens_never_receive_estimated_timestamps(text):
    with pytest.raises(ServiceError, match='unknown_token'):
        _decode(frames(), VOCAB, text, 6)


def test_rejects_nonfinite_or_mismatched_emissions():
    for scores in (frames(90), frames()[:, 1:], frames() * np.nan):
        with pytest.raises(ServiceError, match='invalid_frames'):
            _decode(scores, VOCAB, '片刻', 6)


def test_rejects_non_pinned_assets(tmp_path):
    (tmp_path / 'tokens.txt').write_bytes(b'bad')
    with pytest.raises(ServiceError, match='asset_changed'):
        _asset(tmp_path, 'tokens.txt')
