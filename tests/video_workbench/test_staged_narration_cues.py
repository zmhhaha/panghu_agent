"""Preserve frozen cue coordinates through actual recording evidence."""
from copy import deepcopy

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.audio_store import narration_binding, narration_document
from video_workbench.motion import make_beats, text_sha256
from video_workbench.staged_narration_cues import (
    build_narration_text_map, compare_recording_duration, resolve_recording_cues,
    staged_recording_alignment_beats,
)
from video_workbench.word_alignment import build_word_alignment


@pytest.fixture
def scene():
    audio_input = narration_document(dict(narration='😀 SDK处理任务。', speech_settings=dict(
        pronunciation={'SD': '短写', 'SDK': 'S D K。接着', '接着': '然后'})), {})
    recording = dict(id='recording-1', duration_seconds=4, sha256='a' * 64,
                     spoken_text=audio_input['spoken_text'], input_sha256=narration_binding(audio_input))
    beats = staged_recording_alignment_beats(audio_input)
    items = [dict(text=text, start_time=start, end_time=end) for text, start, end in (
        ('😀', .1, .3), ('SDK', .6, 1.3), ('接着', 1.4, 1.8), ('处理', 2, 2.3), ('任务', 2.5, 3))]
    alignment = build_word_alignment(beats, recording['sha256'], recording['duration_seconds'], items,
        dict(kind='forced_alignment', provider='local', model='aligner', version='revision-1'))
    return dict(audio_input=audio_input, recording=recording, word_alignment=dict(
        audio_version_id=recording['id'], audio_sha256=recording['sha256'], beats=beats, alignment=alignment),
        scene_start_seconds=11, leading_seconds=.25, source_start=13)


def cue(start=2, end=5, excerpt='SDK', **extra):
    return dict(id='cue-sdk', segment_id='segment-a', shot_id='shot-b',
                start=13 + start, end=13 + end, excerpt=excerpt, at_seconds=3.5, **extra)


def test_explicit_mapping_matches_voice_text_through_longest_non_cascading_replacements(scene):
    audio_input = scene['audio_input']
    narration, spoken_text = audio_input['narration'], audio_input['spoken_text']
    assert spoken_text == '😀 S D K。接着处理任务。'
    rules = audio_input['settings']['pronunciation']
    mapping = build_narration_text_map(narration, rules, spoken_text=spoken_text)
    assert mapping['source_sha256'] == text_sha256(narration)
    assert mapping['spoken_sha256'] == text_sha256(spoken_text)
    assert mapping['pronunciation_sha256'] == digest(rules)
    assert mapping['spans'] == [
        dict(source_start=0, source_end=2, spoken_start=0, spoken_end=2, kind='verbatim'),
        dict(source_start=2, source_end=5, spoken_start=2, spoken_end=10, kind='pronunciation'),
        dict(source_start=5, source_end=10, spoken_start=10, spoken_end=15, kind='verbatim'),
    ]
    assert mapping['sha256'] == digest({key: value for key, value in mapping.items() if key != 'sha256'})
    with pytest.raises(ServiceError, match='staged_spoken_text_changed'):
        build_narration_text_map(narration, rules, spoken_text=spoken_text.replace('接着', '然后'))


def test_alignment_uses_explicit_beats_when_replacement_moves_equal_count_sentence_boundaries():
    audio_input = narration_document(dict(narration='SDK处理。结束。', speech_settings=dict(
        pronunciation={'SDK': 'S D K。', '处理。': '处理'})), {})
    source, spoken = audio_input['narration'], audio_input['spoken_text']
    assert len(make_beats(source, spoken)['segments']) == 2
    assert len(staged_recording_alignment_beats(audio_input)['segments']) == 1


def test_alignment_preserves_legacy_beat_digest_when_mapped_sentence_boundaries_match():
    audio_input = narration_document(dict(narration='SDK处理。结束。', speech_settings=dict(
        pronunciation={'SDK': 'S D K'})), {})
    assert staged_recording_alignment_beats(audio_input) == make_beats(
        audio_input['narration'], audio_input['spoken_text'])


def test_split_scene_offsets_and_measured_onset_feed_the_production_clock(scene):
    result = resolve_recording_cues([cue()], **scene)
    assert result['recording']['id'] == scene['recording']['id']
    assert result['alignment_sha256'] == digest(scene['word_alignment']['alignment'])
    assert result['cues'] == [dict(id='cue-sdk', segment_id='segment-a', shot_id='shot-b',
        source_start=15, source_end=18, excerpt='SDK', planned_seconds=3.5, spoken_start=2,
        spoken_end=10, recording_start_seconds=.6, recording_end_seconds=1.8,
        production_seconds=pytest.approx(11.85), status='resolved')]


@pytest.mark.parametrize('start,end,excerpt,reason', [
    (1, 4, ' SD', 'staged_cue_pronunciation_boundary'),
    (3, 5, 'DK', 'staged_cue_pronunciation_boundary'),
    (5, 6, '处', 'word_anchor_unit_boundary_unsupported'),
    (9, 10, '。', 'word_anchor_empty'),
    (2, 5, 'BAD', 'staged_cue_source_changed'),
    (-1, 5, '😀 SDK', 'staged_cue_source_changed'),
])
def test_unverifiable_cue_has_no_inferred_time(scene, start, end, excerpt, reason):
    row = resolve_recording_cues([cue(start, end, excerpt)], **scene)['cues'][0]
    assert (row['status'], row['reason']) == ('pending', reason)
    assert 'production_seconds' not in row


@pytest.mark.parametrize('replacement,reason', [
    ({'recording': None}, 'staged_cue_recording_missing'),
    ({'word_alignment': None}, 'staged_cue_alignment_missing'),
    ({'word_alignment': {}}, 'staged_cue_alignment_changed'),
])
def test_missing_or_unbound_evidence_is_pending(scene, replacement, reason):
    result = resolve_recording_cues([cue()], **dict(scene, **replacement))
    assert result['alignment_sha256'] is None
    assert (result['cues'][0]['status'], result['cues'][0]['reason']) == ('pending', reason)


@pytest.mark.parametrize('key,value,reason', [
    ('id', 'recording-2', 'staged_cue_alignment_changed'),
    ('sha256', 'b' * 64, 'staged_cue_alignment_changed'),
    ('duration_seconds', 4.1, 'staged_cue_alignment_changed'),
    ('stale', True, 'staged_cue_recording_changed'),
    ('spoken_text', '不同的播读稿', 'staged_cue_recording_changed'),
    ('input_sha256', 'b' * 64, 'staged_cue_recording_changed'),
    ('duration_seconds', float('nan'), 'staged_cue_recording_changed'),
])
def test_changed_recording_invalidates_old_timing(scene, key, value, reason):
    original = resolve_recording_cues([cue()], **scene)
    scene['recording'][key] = value
    changed = resolve_recording_cues([cue()], **scene)
    assert changed['sha256'] != original['sha256']
    assert (changed['cues'][0]['status'], changed['cues'][0]['reason']) == ('pending', reason)
    assert 'production_seconds' not in changed['cues'][0]


def test_untrusted_alignment_metadata_cannot_override_recorded_words(scene):
    unused = deepcopy(scene['word_alignment'])
    unused['alignment']['units'][1]['text'] = 'SDD'
    result = resolve_recording_cues([cue()], **dict(scene, word_alignment=unused))
    assert result['cues'][0]['reason'] == 'staged_cue_alignment_changed'


@pytest.mark.parametrize('window,status', [([.6, .7], 'resolved'), ([.4, .6], 'out_of_range')])
def test_cue_window_uses_recording_relative_onset_and_is_half_open(scene, window, status):
    row = resolve_recording_cues([cue(recording_window_seconds=window)], **scene)['cues'][0]
    assert row['status'] == status
    assert row['recording_window_seconds'] == window
    assert row['production_seconds'] == pytest.approx(11.85)


def test_pending_cue_keeps_the_frozen_window_for_verification(scene):
    window = [.6, .7]
    result = resolve_recording_cues([cue(recording_window_seconds=window)], **dict(scene, word_alignment=None))
    assert result['cues'][0]['status'] == 'pending'
    assert result['cues'][0]['recording_window_seconds'] == window


@pytest.mark.parametrize('estimate,measured,tolerance,status', [
    (7.9, 9.4, 1.5, 'within_tolerance'),
    (7.9, 6.39, 1.5, 'out_of_tolerance'),
    (8, 9.2, 1.2, 'within_tolerance'),
    (8, 9.201, 1.2, 'out_of_tolerance'),
    (10, 8.5, 1.5, 'within_tolerance'),
])
def test_duration_tolerance_changes_at_eight_seconds(estimate, measured, tolerance, status):
    result = compare_recording_duration(estimate, measured)
    assert result['tolerance_seconds'] == tolerance
    assert result['status'] == status


def test_recording_duration_result_binds_the_supplied_policy():
    policy = dict(relative=.3, short_estimate_seconds=8, short_absolute_seconds=1.5)
    result = compare_recording_duration(7.9, 10.27, policy)
    assert result['tolerance_seconds'] == 2.37
    assert result['status'] == 'within_tolerance'
    assert result['policy'] == policy
    assert result['sha256'] != compare_recording_duration(7.9, 10.27)['sha256']
