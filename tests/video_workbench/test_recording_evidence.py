"""Candidate evidence has no dependence on an adopted scene or a storyboard."""
from copy import deepcopy
import hashlib
from unittest.mock import Mock

import pytest

from agent_service.contracts import ServiceError
from video_workbench.audio_store import narration_document
from video_workbench.recording_evidence import retry_recording_alignment, verify_recording_evidence
from video_workbench.staged_narration_cues import staged_recording_alignment_beats
from video_workbench.word_alignment import build_word_alignment
from test_speech import wav_bytes


@pytest.fixture
def evidence():
    wav = wav_bytes(frames=16001)
    audio_input = narration_document(dict(narration='光，SDK发光。', speech_settings=dict(
        pronunciation={'SD': '短写', 'SDK': 'S D K。接着', '接着': '然后'})), {})
    beats = staged_recording_alignment_beats(audio_input)
    items = [dict(text=text, start_time=start, end_time=end) for text, start, end in (
        ('光', .05, .2), ('SDK', .31, .62), ('接着', .67, .79), ('发光', 1.66, 1.98))]
    alignment = build_word_alignment(beats, hashlib.sha256(wav).hexdigest(), 16001 / 8000, items,
        dict(kind='forced_alignment', provider='test', model='fixture', version='1'))
    anchors = [dict(start=5, end=7, excerpt='发光'), dict(start=0, end=1, excerpt='光'),
               dict(start=2, end=5, excerpt='SDK')]
    return dict(wav=wav, audio_input=audio_input, alignment=alignment, anchors=anchors)


@pytest.mark.parametrize('kind', ['provider_native', 'forced_alignment'])
def test_maps_original_text_after_replacement_preserving_caller_order(evidence, kind):
    evidence['alignment']['source']['kind'] = kind
    before = deepcopy(evidence)
    assert verify_recording_evidence(**evidence) == [1.66, .05, .31]
    assert evidence == before


def test_repeated_word_resolves_by_position_not_first_occurrence(evidence):
    evidence['alignment']['units'][-1:] = [
        dict(spoken_start=10, spoken_end=11, text='发', start=1.66, end=1.79),
        dict(spoken_start=11, spoken_end=12, text='光', start=1.82, end=1.98)]
    evidence['anchors'] = [dict(start=6, end=7, excerpt='光'), dict(start=0, end=1, excerpt='光')]
    assert verify_recording_evidence(**evidence) == [1.82, .05]


@pytest.mark.parametrize('start,end,excerpt,code', [
    (2, 4, 'SD', 'staged_cue_pronunciation_boundary'),
    (3, 5, 'DK', 'staged_cue_pronunciation_boundary'),
    (6, 7, '光', 'word_anchor_unit_boundary_unsupported'),
    (1, 2, '，', 'word_anchor_empty'),
    (0, 1, '错', 'staged_cue_source_changed'),
    (False, 1, '光', 'staged_cue_source_changed'),
    (-1, 1, '', 'staged_cue_source_changed'),
])
def test_no_interpolation_or_partial_result(evidence, start, end, excerpt, code):
    evidence['anchors'].append(dict(start=start, end=end, excerpt=excerpt))
    with pytest.raises(ServiceError, match=code):
        verify_recording_evidence(**evidence)


@pytest.mark.parametrize('field,value', [
    ('audio_sha256', 'a' * 64), ('audio_seconds', 2.0), ('beats_sha256', 'b' * 64),
    ('spoken_sha256', 'c' * 64), ('units', []), ('source', None),
])
def test_rejects_stale_evidence_including_one_sample_duration_change(evidence, field, value):
    evidence['alignment'][field] = value
    with pytest.raises(ServiceError):
        verify_recording_evidence(**evidence)


@pytest.mark.parametrize('change', ['truncated', 'silent', 'replaced', 'spoken', 'timing', 'order', 'coverage'])
def test_rejects_invalid_audio_text_and_units(evidence, change):
    wav = evidence['wav']
    units = evidence['alignment']['units']
    if change == 'truncated':
        evidence['wav'] = wav[:-2]
    elif change == 'silent':
        evidence['wav'] = wav[:44] + bytes(len(wav) - 44)
        evidence['alignment']['audio_sha256'] = hashlib.sha256(evidence['wav']).hexdigest()
    elif change == 'replaced':
        evidence['wav'] = wav[:-1] + b'X'
    elif change == 'spoken':
        evidence['audio_input']['spoken_text'] = '光，SDK发光。'
    elif change == 'timing':
        units[1].pop('start')
    elif change == 'order':
        units[2]['start'] = .5
    else:
        units.pop(2)
    with pytest.raises(ServiceError):
        verify_recording_evidence(**evidence)


def test_timeout_waits_for_reconciliation_then_retries_only_alignment(evidence):
    align = Mock(side_effect=[TimeoutError(), evidence.pop('alignment')])
    retry = dict(evidence, align=align, upstream_stopped=True, attempts_remaining=2, budget_available=True)
    first = retry_recording_alignment(**retry)
    assert first['status'] == 'pending_reconciliation' and first['alignment_calls'] == 1
    retry.update(upstream_stopped=False, attempts_remaining=1)
    pending = retry_recording_alignment(**retry)
    assert pending['status'] == 'pending_reconciliation' and pending['alignment_calls'] == 0
    retry.update(upstream_stopped=True)
    result = retry_recording_alignment(**retry)
    assert result['status'] == 'aligned' and result['onsets'] == [1.66, .05, .31]
    assert result['audio_sha256'] == first['audio_sha256']
    assert align.call_count == 2
    for call in align.call_args_list:
        assert call.args[0] is evidence['wav']
        assert call.args[1] == staged_recording_alignment_beats(evidence['audio_input'])


@pytest.mark.parametrize('remaining,budget', [(0, True), (1, False)])
def test_exhausted_retries_and_insufficient_budget_require_manual_recovery(evidence, remaining, budget):
    align = Mock(return_value=evidence.pop('alignment'))
    result = retry_recording_alignment(**evidence, align=align, upstream_stopped=True,
                                       attempts_remaining=remaining, budget_available=budget)
    assert result['status'] == 'manual_required' and result['alignment_calls'] == 0
    align.assert_not_called()


def test_retry_rechecks_backend_result_against_original_wav(evidence):
    align = Mock(return_value=dict(evidence.pop('alignment'), audio_sha256='e' * 64))
    with pytest.raises(ServiceError, match='word_alignment_audio_mismatch'):
        retry_recording_alignment(**evidence, align=align, upstream_stopped=True,
                                  attempts_remaining=1, budget_available=True)
    assert align.call_count == 1
