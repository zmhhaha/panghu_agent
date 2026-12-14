"""Offline calibration and sealed, independent evaluation of recording-first timing.

Measure independent machine agreement or attributed listening references.
An automatic score measures consistency, not a human perception threshold.
Keep the freeze digest separately; results do not activate production.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from decimal import Decimal
import hashlib
import io
import json
from pathlib import Path
import wave

from agent_service.contracts import ServiceError, digest
from .alignment_lab import MAX_AUDIO_BYTES, MAX_REPORT_BYTES, read_bounded
from .recording_evidence import verify_recording_evidence
from .audio_store import _wav


EXTENSIONS = {'number', 'acronym', 'polyphone', 'pause'}
SOURCE = ('kind', 'provider', 'model', 'version')
SCHEMA = 'video.recording-qualification.v1'


def _require(condition, code='invalid_recording_qualification'):
    if not condition:
        raise ServiceError(code, 422)


def _name(value):
    return isinstance(value, str) and 0 < len(value) <= 200 and value == value.strip() and value.isprintable()


def _read(path, *, audio=False):
    try:
        if audio:
            return read_bounded(path, MAX_AUDIO_BYTES)
        return json.loads(read_bounded(path, MAX_REPORT_BYTES))
    except (OSError, ValueError) as error:
        raise ServiceError('qualification_input_unreadable', 422) from error


def _pcm_hash(audio):
    # Ancillary RIFF metadata can change without changing the recording.
    with wave.open(io.BytesIO(audio), 'rb') as wav:
        return hashlib.sha256(wav.readframes(wav.getnframes())).hexdigest()


def _asset(manifest, filename):
    _require(_name(filename) and not Path(filename).is_absolute())
    base = manifest.resolve().parent
    path = (base / filename).resolve()
    _require(path.is_relative_to(base))
    return path


def _rows(path, field):
    data = _read(path)
    _require(type(data) is dict and set(data) == {field})
    rows = data[field]
    _require(type(rows) is list and 1 <= len(rows) <= 1000)
    _require(all(type(row) is dict and _name(row.get('id')) for row in rows))
    index = {row['id']: row for row in rows}
    _require(len(index) == len(rows), 'duplicate_qualification_id')
    return index


def _references(sample, ref, seconds):
    _require(type(ref) is dict and set(ref) == {'audio_sha256', 'reviewer', 'anchors'})
    _require(ref['reviewer'] is None or _name(ref['reviewer']))
    rows = ref['anchors']
    _require(type(rows) is list and 1 <= len(rows) <= 300)
    text = sample['audio_input'].get('narration')
    _require(_name(sample.get('voice')) and type(text) is str)
    end, last = 0, -1
    for row in rows:
        _require(type(row) is dict and set(row) == {'start', 'end', 'excerpt', 'reference_ms'})
        a, b, ms = row['start'], row['end'], row['reference_ms']
        _require(type(a) is int and type(b) is int and end <= a < b <= len(text)
                 and text[a:b] == row['excerpt'] and text[a:b].strip())
        end = b
        if ms is not None:
            _require(type(ms) is int and last < ms < seconds * 1000)
            last = ms
    return bool(ref['reviewer']) and all(r['reference_ms'] is not None for r in rows)


def _native_ms(sample, evidence, checksum, anchors, seconds):
    # SAPI reports 100 ns ticks at exact word starts, not intra-word positions.
    inp = sample['audio_input']
    text = inp['narration']
    _require(evidence.get('voice') == sample['voice'] and
             evidence.get('spoken_text') == inp.get('spoken_text') == text and
             evidence.get('audio_sha256') == evidence.get('replay_sha256') == checksum,
             'qualification_native_mismatch')
    events = evidence.get('events')
    _require(type(events) is list and 0 < len(events) <= len(text))
    times = {}
    end, previous = 0, -1
    for event in events:
        _require(type(event) is dict)
        start, size, ticks = (event.get(k) for k in ('position', 'count', 'ticks'))
        _require(type(start) is int and type(size) is int and size > 0 and
                 end <= start < start + size <= len(text) and text[start:start+size] == event.get('text')
                 and type(ticks) is int and previous < ticks < seconds * 10_000_000,
                 'qualification_native_event_invalid')
        times[start] = Decimal(ticks) / 10000
        end, previous = start + size, ticks
    _require(all(a['start'] in times for a in anchors), 'qualification_native_onset_missing')
    return [times[a['start']] for a in anchors]


def _automatic(sample, evidence, audio, info, anchors, duration):
    _require(type(evidence) is dict)
    source = evidence.get('source')
    _require(type(source) is dict and set(source) == set(SOURCE) and all(_name(v) for v in source.values()))
    main = sample['source']
    _require(source['model'] != main['model'] and source['version'] != main['version'],
             'qualification_same_aligner')
    if source['kind'] == 'provider_native':
        times = _native_ms(sample, evidence, info['audio_sha256'], anchors, duration)
    else:
        _require(source['kind'] == 'forced_alignment')
        starts = verify_recording_evidence(audio, sample['audio_input'], evidence, anchors)
        times = [Decimal(str(t)) * 1000 for t in starts]
    info.update(reference_source=source, evidence_sha256=digest(evidence))
    return times


def _dataset(manifest, observations=None):
    samples = _rows(manifest, 'samples')
    _require(len({'automatic_reference' in s for s in samples.values()}) == 1,
             'qualification_mixed_reference_modes')
    results = _rows(observations, 'results') if observations is not None else None
    if results is not None:
        _require(results.keys() == samples.keys(), 'qualification_result_set_changed')
    records, seen = [], set()
    for identity, sample in sorted(samples.items()):
        source = sample.get('source')
        _require(type(source) is dict and set(source) == set(SOURCE)
                 and all(_name(source[k]) for k in SOURCE)
                 and source['kind'] in ('forced_alignment', 'provider_native'))
        _require(type(sample.get('audio_input')) is dict and type(sample.get('tags')) is list
                 and all(_name(tag) for tag in sample['tags']))
        settings = sample['audio_input'].get('settings')
        _require(type(settings) is dict and settings.get('voice', sample.get('voice')) == sample.get('voice'),
                 'qualification_voice_changed')
        audio = _read(_asset(manifest, sample.get('audio')), audio=True)
        duration = _wav(audio).duration_seconds
        checksum = hashlib.sha256(audio).hexdigest()
        pcm = _pcm_hash(audio)
        _require(pcm not in seen, 'duplicate_qualification_audio')
        seen.add(pcm)
        ref = _read(_asset(manifest, sample.get('reference')))
        ready = _references(sample, ref, duration)
        _require(ref['audio_sha256'] == checksum, 'qualification_audio_changed')
        info = dict(id=identity, voice=sample['voice'], source=source,
                    audio_sha256=checksum, pcm_sha256=pcm, reference_sha256=digest(ref), sample_sha256=digest(sample),
                    anchors=len(ref['anchors']), reviewed=ready, tags=sample['tags'])
        if 'automatic_reference' in sample:
            _require(ref['reviewer'] is None and all(a['reference_ms'] is None for a in ref['anchors']),
                     'qualification_mixed_reference_modes')
            evidence = _read(_asset(manifest, sample['automatic_reference']))
            expected = _automatic(sample, evidence, audio, info, ref['anchors'], duration)
        elif ready:
            expected = [a['reference_ms'] for a in ref['anchors']]
        records.append(info)
        if results is None:
            continue
        observation = results[identity]
        _require(type(observation.get('manual')) is bool and 'alignment' in observation)
        for metric in ('elapsed_ms', 'cost_micros'):
            n = observation.get(metric)
            _require(type(n) is int and 0 <= n < 2**53)
            info[metric] = n
        info.update(manual=observation['manual'], errors_ms=[], alignment_sha256=None)
        if observation['alignment'] is None:
            continue
        document = _read(_asset(observations, observation['alignment']))
        _require(type(document) is dict and document.get('source') == source,
                 'qualification_model_changed')
        starts = verify_recording_evidence(audio, sample['audio_input'], document, ref['anchors'])
        info['alignment_sha256'] = digest(document)
        if ready or 'reference_source' in info:
            # Preserve sub-millisecond precision without changing a threshold boundary.
            differences = [Decimal(str(actual)) * 1000 - target
                           for actual, target in zip(starts, expected, strict=True)]
            info['errors_ms'] = [float(abs(delta)) for delta in differences]
            if 'reference_source' in info:
                info['agreement'] = [dict(excerpt=a['excerpt'], start=a['start'], delta_ms=float(delta))
                                     for a, delta in zip(ref['anchors'], differences, strict=True)]
    return records


def _group(record):
    return (record['voice'], *(record['source'][key] for key in SOURCE),
            *(record.get('reference_source', {}).get(key, '') for key in SOURCE))


def _summarize(records, limits=None):
    groups = defaultdict(list)
    for row in records:
        groups[_group(row)].append(row)
    reports = []
    for _, rows in sorted(groups.items()):
        errors = sorted(value for r in rows for value in r['errors_ms'])
        total = sum(r['anchors'] for r in rows)
        missing = sum(r['anchors'] for r in rows if r['alignment_sha256'] is None)
        auto = sum(not r['manual'] and r['alignment_sha256'] is not None for r in rows)
        # Nearest rank: ceil(.95 * n), one based.
        p95 = errors[(95 * len(errors) - 1) // 100] if errors else None
        peak = max(r['elapsed_ms'] for r in rows)
        cost = sum(r['cost_micros'] for r in rows)
        passed = (limits is not None and auto == len(rows) and len(errors) == total
                  and p95 <= limits['p95_ms'] and peak <= limits['timeout_ms']
                  and ('max_ms' not in limits or errors[-1] <= limits['max_ms'])
                  and cost <= limits['max_cost_micros'])
        reports.append(dict(voice=rows[0]['voice'], source=rows[0]['source'], samples=len(rows),
                            reference_source=rows[0].get('reference_source'),
                            anchors=total, measured=len(errors), missed=missing, p95_ms=p95,
                            max_ms=max(errors, default=None), manual_count=sum(r['manual'] for r in rows),
                            auto_success_count=auto, auto_success_rate=auto / len(rows),
                            elapsed_ms=sum(r['elapsed_ms'] for r in rows), max_elapsed_ms=peak,
                            cost_micros=cost, passed=passed))
    return reports


def calibrate(manifest, results):
    rows = _dataset(Path(manifest), Path(results))
    status = 'measured'
    if any(not r['reviewed'] and 'reference_source' not in r for r in rows):
        status = 'reference_pending'
    elif any(r['alignment_sha256'] is None for r in rows):
        status = 'incomplete'
    return dict(status=status, measure=_measure(rows), groups=_summarize(rows), records=rows)


def _measure(rows):
    return 'machine_agreement' if 'reference_source' in rows[0] else 'human_reference'


def _limits(values, measure):
    keys = {'p95_ms', 'timeout_ms', 'max_cost_micros'}
    if measure == 'machine_agreement':
        keys.add('max_ms')
    _require(type(values) is dict and set(values) == keys)
    _require(all(type(n) is int and 0 <= n < 2**53 for n in values.values()))
    _require(0 < values['p95_ms'] <= 1000 and values['timeout_ms'] > 0)
    if 'max_ms' in keys:
        _require(values['p95_ms'] <= values['max_ms'] <= 1000)
    return values.copy()


def freeze(manifest, results, holdout, limits):
    """Pin an unseen evaluation set, not the aligner's predictions for that set."""
    report = calibrate(manifest, results)
    _require(report['status'] == 'measured', 'qualification_calibration_incomplete')
    calibration = report['records']
    test = _dataset(Path(holdout))
    _require(all(r['reviewed'] or 'reference_source' in r for r in test), 'qualification_references_pending')
    measure = report['measure']
    limits = _limits(limits, measure)
    if measure == 'machine_agreement':
        _require(all(g['passed'] for g in _summarize(calibration, limits)),
                 'qualification_calibration_out_of_bounds')
    _require(sum('original' in r['tags'] for r in calibration) >= 9)
    for batch in (calibration, test):
        _require(EXTENSIONS <= {tag for r in batch for tag in r['tags']},
                 'qualification_coverage_incomplete')
    _require(set(map(_group, test)) == set(map(_group, calibration)), 'qualification_groups_changed')
    _require(not {r['pcm_sha256'] for r in calibration}.intersection(r['pcm_sha256'] for r in test),
             'qualification_audio_overlap')
    return dict(schema=SCHEMA, percentile='nearest_rank', measure=measure, limits=limits,
                calibration_sha256=digest(report), calibration_count=len(calibration),
                holdout=test, holdout_count=len(test))


def evaluate(frozen, expected_sha256, holdout, results):
    _require(type(frozen) is dict and frozen.get('schema') == SCHEMA
             and frozen.get('percentile') == 'nearest_rank' and digest(frozen) == expected_sha256,
             'qualification_freeze_changed')
    measure = frozen.get('measure', 'human_reference')
    limits = _limits(frozen['limits'], measure)
    rows = _dataset(Path(holdout), Path(results))
    _require(_measure(rows) == measure, 'qualification_reference_mode_changed')
    pinned = frozen['holdout']
    _require(len(rows) == len(pinned) == frozen['holdout_count'] and
             all({k: row[k] for k in snapshot} == snapshot
                 for row, snapshot in zip(rows, pinned, strict=True)), 'qualification_holdout_changed')
    groups = _summarize(rows, limits)
    status = 'passed' if all(g['passed'] for g in groups) else 'failed'
    return dict(status=status, measure=measure, freeze_sha256=expected_sha256, groups=groups, records=rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='action', required=True)
    for action in ('calibrate', 'freeze', 'evaluate'):
        cmd = sub.add_parser(action)
        cmd.add_argument('manifest', type=Path)
        cmd.add_argument('results', type=Path)
        cmd.add_argument('--output', type=Path, required=True)
        if action == 'freeze':
            cmd.add_argument('--holdout', type=Path, required=True)
            cmd.add_argument('--limits', type=Path, required=True)
        elif action == 'evaluate':
            cmd.add_argument('--frozen', type=Path, required=True)
            cmd.add_argument('--sha256', required=True)
    args = parser.parse_args()
    if args.action == 'calibrate':
        report = calibrate(args.manifest, args.results)
    elif args.action == 'freeze':
        report = freeze(args.manifest, args.results, args.holdout, _read(args.limits))
    else:
        report = evaluate(_read(args.frozen), args.sha256, args.manifest, args.results)
    with args.output.open('x', encoding='utf8') as output:
        json.dump(report, output, indent=2, ensure_ascii=False, allow_nan=False)
    print(report.get('status', 'frozen'), digest(report))
    if report.get('status') in ('failed', 'reference_pending', 'incomplete'):
        raise SystemExit(2)


if __name__ == '__main__':
    try:
        main()
    except (ServiceError, OSError, ValueError) as error:
        raise SystemExit(str(error)) from None
