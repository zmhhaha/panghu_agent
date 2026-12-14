"""Independent calibration and holdout checks using synthetic PCM fixtures only."""
import hashlib
import json

import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.alignment_qualification import calibrate, evaluate, freeze
from video_workbench.audio_store import narration_document
from video_workbench.staged_narration_cues import staged_recording_alignment_beats
from video_workbench.word_alignment import build_word_alignment
from test_speech import wav_bytes


LIMITS = dict(p95_ms=100, timeout_ms=60000, max_cost_micros=0)
EXTRA = ['number', 'acronym', 'polyphone', 'pause']
TEXT = dict(original='阳光', number='499', acronym='RAG', polyphone='银行', pause='稍等……片刻')


def write(path, document):
    path.write_text(json.dumps(document, ensure_ascii=False), encoding='utf-8')
    return path


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def dataset(directory, name, tags):
    samples, rows = [], []
    for index, tag in enumerate(tags):
        key = f'{name}-{index}'
        # Different bytes for every sample, including holdout samples of the same text.
        frames = 8000 + index + (100 if name == 'holdout' else 0)
        wav = wav_bytes(frames=frames)
        checksum = hashlib.sha256(wav).hexdigest()
        audio = directory / (key + '.wav')
        audio.write_bytes(wav)
        native = tag == 'pause'
        voice = 'voice-b' if native else 'voice-a'
        source = dict(kind='provider_native' if native else 'forced_alignment',
                      provider='fixture', model='aligner', version='1')
        text = TEXT[tag]
        audio_input = narration_document(dict(narration=text), dict(voice=voice, model='fixture'))
        beats = staged_recording_alignment_beats(audio_input)
        alignment = build_word_alignment(beats, checksum, frames / 8000,
            [dict(text=text, start_time=.25, end_time=.75)], source)
        result = write(directory / (key + '.alignment.json'), alignment)
        anchor = dict(start=0, end=len(text), excerpt=text, reference_ms=270 if native else 240)
        reference = write(directory / (key + '.reference.json'),
                          dict(audio_sha256=checksum, reviewer='test-reviewer', anchors=[anchor]))
        samples.append(dict(id=key, voice=voice, source=source, audio=audio.name, audio_input=audio_input,
                            reference=reference.name, tags=[tag]))
        rows.append(dict(id=key, alignment=result.name, elapsed_ms=125, cost_micros=0, manual=False))
    return (write(directory / (name + '.json'), dict(samples=samples)),
            write(directory / (name + '.results.json'), dict(results=rows)))


@pytest.fixture
def datasets(tmp_path):
    return (*dataset(tmp_path, 'calibration', ['original'] * 9 + EXTRA),
            *dataset(tmp_path, 'holdout', EXTRA))


def reference_path(manifest, index=0):
    return manifest.parent / read(manifest)['samples'][index]['reference']


def test_calibration_and_independent_holdout_preserve_group_errors(datasets):
    manifest, results, holdout, actual = datasets
    report = calibrate(manifest, results)
    assert report['status'] == 'measured'
    assert sorted(group['p95_ms'] for group in report['groups']) == pytest.approx([10, 20])
    assert sorted(group['auto_success_count'] for group in report['groups']) == [1, 12]
    assert all(group['missed'] == group['manual_count'] == 0 for group in report['groups'])
    frozen = freeze(manifest, results, holdout, LIMITS)
    outcome = evaluate(frozen, digest(frozen), holdout, actual)
    assert outcome['status'] == 'passed'
    assert sorted(group['auto_success_count'] for group in outcome['groups']) == [1, 3]


@pytest.mark.parametrize('target', ['calibration', 'holdout'])
def test_unfinished_human_annotation_cannot_freeze(datasets, target):
    manifest, results, holdout, _ = datasets
    path = reference_path(manifest if target == 'calibration' else holdout)
    ref = read(path)
    ref['reviewer'] = ref['anchors'][0]['reference_ms'] = None
    write(path, ref)
    if target == 'calibration':
        assert calibrate(manifest, results)['status'] == 'reference_pending'
    with pytest.raises(ServiceError):
        freeze(manifest, results, holdout, LIMITS)


@pytest.mark.parametrize('rewrap', [False, True])
def test_overlapping_audio_is_rejected_even_with_distinct_paths_and_ids(datasets, rewrap):
    manifest, results, holdout, _ = datasets
    original = manifest.parent / read(manifest)['samples'][9]['audio']
    other = holdout.parent / read(holdout)['samples'][0]['audio']
    audio = original.read_bytes()
    if rewrap:
        audio += b'JUNK\x04\x00\x00\x00test'
        audio = audio[:4] + (len(audio) - 8).to_bytes(4, 'little') + audio[8:]
    other.write_bytes(audio)
    path = reference_path(holdout)
    write(path, dict(read(path), audio_sha256=hashlib.sha256(other.read_bytes()).hexdigest()))
    with pytest.raises(ServiceError, match='qualification_audio_overlap'):
        freeze(manifest, results, holdout, LIMITS)


def test_recorded_voice_must_match_reported_voice(datasets):
    manifest, results, _, _ = datasets
    data = read(manifest)
    data['samples'][0]['voice'] = 'other-voice'
    with pytest.raises(ServiceError, match='qualification_voice_changed'):
        calibrate(write(manifest, data), results)


def test_missing_wav_or_unreadable_json_is_invalid(datasets):
    manifest, results, _, _ = datasets
    data = read(manifest)
    data['samples'][0]['audio'] = 'absent.wav'
    with pytest.raises(ServiceError, match='qualification_input_unreadable'):
        calibrate(write(manifest, data), results)
    results.write_bytes(b'{')
    with pytest.raises(ServiceError, match='qualification_input_unreadable'):
        calibrate(manifest, results)


@pytest.mark.parametrize('change', ['original_count', 'calibration_tags', 'holdout_tags',
                                    'holdout_source', 'duplicate_id', 'reference_digest'])
def test_invalid_manifests_or_sample_coverage_cannot_freeze(datasets, change):
    manifest, results, holdout, _ = datasets
    calibration, independent = read(manifest), read(holdout)
    if change == 'original_count':
        calibration['samples'][0]['tags'] = ['number']
    elif change == 'calibration_tags':
        calibration['samples'][9]['tags'] = ['original']
    elif change == 'holdout_tags':
        independent['samples'][0]['tags'] = ['polyphone']
    elif change == 'holdout_source':
        independent['samples'][0]['source']['version'] = '2'
    elif change == 'duplicate_id':
        independent['samples'][1]['id'] = independent['samples'][0]['id']
    else:
        path = reference_path(holdout)
        write(path, dict(read(path), audio_sha256='d' * 64))
    write(manifest, calibration)
    write(holdout, independent)
    with pytest.raises(ServiceError):
        freeze(manifest, results, holdout, LIMITS)


@pytest.mark.parametrize('target', ['calibration', 'holdout'])
@pytest.mark.parametrize('change', ['missing', 'duplicate'])
def test_result_rows_must_match_exactly(datasets, target, change):
    manifest, results, holdout, actual = datasets
    path = results if target == 'calibration' else actual
    rows = read(path)['results']
    if change == 'missing':
        rows.pop()
    else:
        rows.append(rows[0])
    write(path, dict(results=rows))
    if target == 'calibration':
        with pytest.raises(ServiceError):
            freeze(manifest, results, holdout, LIMITS)
    else:
        frozen = freeze(manifest, results, holdout, LIMITS)
        with pytest.raises(ServiceError):
            evaluate(frozen, digest(frozen), holdout, actual)


@pytest.mark.parametrize('change', ['frozen', 'expected_digest', 'reference', 'manifest'])
def test_changes_after_freeze_do_not_authorize_new_evaluation(datasets, change):
    manifest, results, holdout, actual = datasets
    frozen = freeze(manifest, results, holdout, LIMITS)
    expected = digest(frozen)
    if change == 'frozen':
        frozen['unapproved'] = True
    elif change == 'expected_digest':
        expected = 'a' * 64
    elif change == 'reference':
        path = reference_path(holdout)
        ref = read(path)
        ref['anchors'][0]['reference_ms'] += 1
        write(path, ref)
    else:
        updated = read(holdout)
        updated['samples'][0]['tags'] = ['number', 'acronym']
        write(holdout, updated)
    with pytest.raises(ServiceError):
        evaluate(frozen, expected, holdout, actual)


@pytest.mark.parametrize('change', ['manual', 'missed', 'cost', 'timeout', 'error'])
def test_one_failing_group_blocks_release(datasets, change):
    manifest, results, holdout, actual = datasets
    frozen = freeze(manifest, results, holdout, LIMITS)
    rows = read(actual)['results']
    row = rows[-1]
    if change == 'manual':
        row['manual'] = True
    elif change == 'missed':
        row['alignment'] = None
    elif change == 'cost':
        row['cost_micros'] = 1
    elif change == 'timeout':
        row['elapsed_ms'] = LIMITS['timeout_ms'] + 1
    else:
        path = actual.parent / row['alignment']
        alignment = read(path)
        alignment['units'][0]['start'] = .4
        write(path, alignment)
    write(actual, dict(results=rows))
    outcome = evaluate(frozen, digest(frozen), holdout, actual)
    assert outcome['status'] == 'failed'
    if change == 'manual':
        assert sum(group['manual_count'] for group in outcome['groups']) == 1
        assert sum(group['auto_success_count'] for group in outcome['groups']) == 3
    elif change == 'missed':
        assert sum(group['missed'] for group in outcome['groups']) == 1
    elif change == 'error':
        assert max(group['p95_ms'] for group in outcome['groups']) == pytest.approx(130)
