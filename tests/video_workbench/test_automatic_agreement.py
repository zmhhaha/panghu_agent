"""Synthetic evidence for machine agreement, never human listening references."""
import pytest

from agent_service.contracts import ServiceError, digest
from video_workbench.alignment_qualification import calibrate, evaluate, freeze
from test_alignment_qualification import EXTRA, LIMITS, dataset, read, write


MACHINE_LIMITS = dict(LIMITS, max_ms=120)


def automatic_dataset(directory, name, tags):
    manifest, results = dataset(directory, name, tags)
    samples = read(manifest)['samples']
    rows = read(results)['results']
    for sample, row in zip(samples, rows, strict=True):
        path = directory / sample['reference']
        ref = read(path)
        ref['reviewer'] = ref['anchors'][0]['reference_ms'] = None
        write(path, ref)
        primary_path = directory / row['alignment']
        primary = read(primary_path)
        sample['source']['kind'] = 'forced_alignment'
        primary['source'] = sample['source']
        write(primary_path, primary)
        if sample['tags'] == ['pause']:
            text = sample['audio_input']['spoken_text']
            evidence = dict(
                source=dict(kind='provider_native', provider='sapi', model='speech-events', version='v2'),
                spoken_text=text, voice=sample['voice'], audio_sha256=ref['audio_sha256'],
                replay_sha256=ref['audio_sha256'],
                events=[dict(position=0, count=2, text=text[:2], ticks=2_702_500),
                        dict(position=4, count=2, text=text[4:], ticks=6_000_000)])
        else:
            evidence = read(primary_path)
            evidence['source'] = dict(kind='forced_alignment', provider='fixture', model='secondary', version='v3')
            evidence['units'][0]['start'] = .24
        sample['automatic_reference'] = sample['id'] + '.machine.json'
        write(directory / sample['automatic_reference'], evidence)
    write(manifest, dict(samples=samples))
    return manifest, results


def evidence_path(manifest, index=0):
    return manifest.parent / read(manifest)['samples'][index]['automatic_reference']


def test_forced_and_native_agreement_are_not_listening_approvals(tmp_path):
    manifest, results = automatic_dataset(tmp_path, 'calibration', ['original'] * 9 + EXTRA)
    independent, actual = automatic_dataset(tmp_path, 'holdout', EXTRA)
    calibration = calibrate(manifest, results)
    assert calibration['status'] == 'measured'
    assert sorted(g['p95_ms'] for g in calibration['groups']) == [10, 20.25]
    frozen = freeze(manifest, results, independent, MACHINE_LIMITS)
    assert frozen['measure'] == 'machine_agreement'
    outcome = evaluate(frozen, digest(frozen), independent, actual)
    assert outcome['status'] == 'passed'
    for report in (calibration, outcome):
        assert report['measure'] == 'machine_agreement'
        assert all(r['reviewed'] is False for r in report['records'])
        assert {g['reference_source']['kind'] for g in report['groups']} == {'forced_alignment', 'provider_native'}
        assert sorted(g['max_ms'] for g in report['groups']) == [10, 20.25]
        assert {r['agreement'][0]['delta_ms'] for r in report['records']} == {-20.25, 10}


@pytest.mark.parametrize('change,reason', [
    ('self', 'qualification_same_aligner'), ('same_model', 'qualification_same_aligner'),
    ('same_version', 'qualification_same_aligner'), ('wrong_wav', 'word_alignment_audio_mismatch'),
    ('wrong_voice', 'qualification_voice_changed'), ('missing', 'qualification_input_unreadable'),
    ('mixed_rows', 'qualification_mixed_reference_modes'), ('human', 'qualification_mixed_reference_modes'),
])
def test_reference_must_be_independent_and_bound_to_the_input(tmp_path, change, reason):
    manifest, results = automatic_dataset(tmp_path, 'calibration', ['original', 'pause'])
    data = read(manifest)
    sample = data['samples'][0]
    path = evidence_path(manifest)
    evidence = read(path)
    if change == 'self':
        sample['automatic_reference'] = read(results)['results'][0]['alignment']
    elif change in ('same_model', 'same_version'):
        key = change.removeprefix('same_')
        evidence['source'][key] = sample['source'][key]
    elif change == 'wrong_wav':
        evidence['audio_sha256'] = 'f' * 64
    elif change == 'wrong_voice':
        sample['audio_input']['settings']['voice'] = 'other'
    elif change == 'missing':
        sample['automatic_reference'] = 'absent.json'
    elif change == 'mixed_rows':
        del sample['automatic_reference']
    else:
        ref = tmp_path / sample['reference']
        write(ref, dict(read(ref), reviewer='listener'))
    write(manifest, data)
    write(path, evidence)
    with pytest.raises(ServiceError, match=reason):
        calibrate(manifest, results)


@pytest.mark.parametrize('change,reason', [
    ('voice', 'qualification_native_mismatch'), ('spoken_text', 'qualification_native_mismatch'),
    ('replay_sha256', 'qualification_native_mismatch'), ('audio_sha256', 'qualification_native_mismatch'),
    ('offset', 'qualification_native_event_invalid'), ('missing', 'qualification_native_onset_missing'),
    ('order', 'qualification_native_event_invalid'), ('past_end', 'qualification_native_event_invalid'),
])
def test_sapi_replay_requires_exact_word_positions_and_monotone_ticks(tmp_path, change, reason):
    manifest, results = automatic_dataset(tmp_path, 'calibration', ['pause'])
    path = evidence_path(manifest)
    evidence = read(path)
    events = evidence['events']
    if change == 'offset':
        events[0]['position'] = 1
    elif change == 'missing':
        events.pop(0)
    elif change == 'order':
        events[1]['ticks'] = events[0]['ticks']
    elif change == 'past_end':
        events[1]['ticks'] = 10_000_000
    else:
        evidence[change] = 'wrong'
    write(path, evidence)
    with pytest.raises(ServiceError, match=reason):
        calibrate(manifest, results)


@pytest.mark.parametrize('field', ['model', 'version'])
def test_replacing_the_reference_aligner_after_freeze_is_rejected(tmp_path, field):
    manifest, results = automatic_dataset(tmp_path, 'calibration', ['original'] * 9 + EXTRA)
    independent, actual = automatic_dataset(tmp_path, 'holdout', EXTRA)
    frozen = freeze(manifest, results, independent, MACHINE_LIMITS)
    path = evidence_path(independent)
    evidence = read(path)
    evidence['source'][field] = 'new'
    write(path, evidence)
    with pytest.raises(ServiceError, match='qualification_holdout_changed'):
        evaluate(frozen, digest(frozen), independent, actual)


def test_calibration_outlier_blocks_freeze_even_when_p95_passes(tmp_path):
    # The 20th value is not counted in the 95th percentile's nearest rank.
    manifest, results = automatic_dataset(tmp_path, 'calibration', ['original'] * 17 + EXTRA)
    independent, _ = automatic_dataset(tmp_path, 'holdout', EXTRA)
    path = evidence_path(manifest)
    ref = read(path)
    ref['units'][0]['start'] = .371
    write(path, ref)
    group = next(g for g in calibrate(manifest, results)['groups'] if g['samples'] == 20)
    assert group['p95_ms'] == 10 and group['max_ms'] == 121
    with pytest.raises(ServiceError, match='qualification_calibration_out_of_bounds'):
        freeze(manifest, results, independent, MACHINE_LIMITS)


@pytest.mark.parametrize('limits', [LIMITS, dict(LIMITS, max_ms=99)])
def test_machine_reference_requires_an_explicit_absolute_cap(tmp_path, limits):
    manifest, results = automatic_dataset(tmp_path, 'calibration', ['original'] * 9 + EXTRA)
    independent, _ = automatic_dataset(tmp_path, 'holdout', EXTRA)
    with pytest.raises(ServiceError):
        freeze(manifest, results, independent, limits)
