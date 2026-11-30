"""Constrained CTC emission and byte-BPE custody without model downloads."""

import pytest

from agent_service.contracts import ServiceError
from video_workbench.alignment_zipformer import _alphabet, _backend_items, _forced_path, _greedy_path


def test_ctc_repeated_labels_require_separate_acoustic_runs():
    np = pytest.importorskip('numpy')
    acoustic = np.array([[-5, 0], [0, -5], [-5, 0], [0, -5]])
    alignment, _ = _forced_path(acoustic, [1, 1])
    assert alignment == [(0, 1), (2, 3)]
    assert _greedy_path(acoustic) == [(1, 0, 1), (1, 2, 3)]
    with pytest.raises(ServiceError, match='alignment_zipformer_no_ctc_path'):
        _forced_path(acoustic[:2], [1, 1])


def test_merged_character_has_one_interval_and_multiple_characters_keep_one_span():
    alphabet = _alphabet()
    encoded = ''.join(alphabet[byte] for byte in '甲文字'.encode())
    assert _backend_items(['▁' + encoded[:1], encoded[1:3], encoded[3:]], [(0, 1), (2, 3), (6, 8)], 1,
                          alphabet) == [
        dict(text='甲', start_time=0, end_time=.12),
        dict(text='文字', start_time=.24, end_time=.32),
    ]
