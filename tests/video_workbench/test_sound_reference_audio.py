import numpy as np

from video_workbench.alignment_zipformer import _alphabet
from video_workbench.sound_reference_audio import _differences, _low_spans, _timed_characters


def test_zipformer_byte_tokens_keep_the_timestamp_of_the_first_byte():
    alphabet = _alphabet()
    encoded = ''.join(alphabet[byte] for byte in '铁的'.encode('utf-8'))
    assert _timed_characters(['▁' + encoded[:2], encoded[2:3], encoded[3:]],
                             [0.1, 0.2, 0.4], 1, 15) == [('铁', 15.1), ('的', 15.4)]
    assert not _timed_characters([encoded[:2]], [0.3], 1, 0)


def test_differences_require_matching_words_and_highlight_the_same_semantic_gap():
    text = '这个答案就是铁呀'
    source = list(zip(text, (0.2, 0.4, 0.6, 0.8, 1.0, 1.2, 1.8, 2.0), strict=True))
    speech = list(zip(text, (0.1, 0.3, 0.5, 0.7, 0.9, 1.1, 1.3, 1.5), strict=True))
    points = _differences(text, source, speech, [(1.27, 1.68)], [])
    pause = next(point for point in points if point['kind'] == 'pause')
    assert pause['anchor'] == '这个答案就是｜铁呀'
    assert pause['source_duration_ms'] == 410 and pause['speech_duration_ms'] == 0
    assert pause['source_seconds'] == 0.85 and pause['speech_seconds'] == 0.75
    assert _differences('这段录音对应的文案完全不同', source, speech, [], []) is None


def test_low_level_regions_ignore_leading_and_trailing_silence():
    silence = np.zeros(4800, dtype=np.int16)
    active = np.full(4800, 1000, dtype=np.int16)
    assert _low_spans(np.concatenate([silence, active, silence, active, silence])) == [(0.6, 0.9)]
