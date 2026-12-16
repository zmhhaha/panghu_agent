"""Objective narration screening bound to the exact candidate WAV and frozen Skill.

Only run host-owned measurements. A published listening protocol does not
establish a calibrated native audio route, so no perceptual verdict is emitted.
"""
from __future__ import annotations

from hashlib import sha256
import json
import math
import re
import subprocess

from agent_service.contracts import ServiceError, digest
from agent_service import evaluation_skills


SKILL_ID = evaluation_skills.NARRATION_SKILL_ID
RESULT_SCHEMA = 'panghu.narration-blind-review.result.v1'
QUIET_FILTER = 'silencedetect=noise=-45dB:d=0.08'
LOUDNESS_FILTER = 'loudnorm=print_format=json'


def freeze(state):
    repository = evaluation_skills.configured_repository()
    if repository.supports(SKILL_ID):
        binding = repository.freeze(SKILL_ID)
        try:
            fields = json.loads(binding['files']['references/result.schema.json'])['properties']
            version = re.search(r'^\s*version:\s*["\x27]?([\w.+-]+)', binding['files']['SKILL.md'], re.M)
            if (not version or fields['schema']['const'] != RESULT_SCHEMA
                    or 'objective_only' not in fields['mode']['enum']):
                raise ValueError()
        except (ValueError, KeyError, TypeError) as exc:
            raise ServiceError('candidate_narration_review_incompatible', 503) from exc
        state['narration_skill_binding'] = binding
        state['narration_skill'] = dict(evaluation_skills.receipt(binding), skill_version=version[1])


def _metric(metric, value, unit, method, scope='full clip'):
    return dict(candidate='X', metric=metric, value=value, unit=unit, method=method, scope=scope)


def _level(value):
    number = float(value)
    return number if math.isfinite(number) else None


def _measure(wav, duration, timeout):
    # Same input metrics and quiet threshold as measure_pair.py. Limit output
    # to the longest regions for bounded snapshots even for pathological audio.
    process = subprocess.run(['ffmpeg', '-hide_banner', '-nostdin', '-threads', '1',
        '-protocol_whitelist', 'pipe', '-f', 'wav', '-i', 'pipe:0', '-af',
        f'{QUIET_FILTER},{LOUDNESS_FILTER}', '-f', 'null', '-'], input=wav,
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=timeout, check=True)
    log = process.stderr.decode('utf-8', 'replace')
    block = re.search(r'\{\s*"input_i"\s*:[^{}]+\}', log)
    if block is None:
        raise ValueError('missing loudnorm output')
    loudness = json.loads(block.group())
    metrics = [_metric('integrated_loudness', _level(loudness['input_i']), 'LUFS', 'FFmpeg loudnorm'),
               _metric('true_peak', _level(loudness['input_tp']), 'dBTP', 'FFmpeg loudnorm')]
    quiet = []
    start = None
    for edge, text in re.findall(r'silence_(start|end):\s*([-+.\deE]+)', log):
        if edge == 'start':
            start = float(text)
        elif start is not None:
            end = min(float(text), duration)
            if 0 <= start < end:
                quiet.append((start, end))
            start = None
    metrics.append(_metric('quiet_region_count', len(quiet), 'regions', QUIET_FILTER))
    longest = sorted(quiet, key=lambda interval: interval[0] - interval[1])[:8]
    for index, (start, end) in enumerate(sorted(longest), 1):
        scope = f'threshold-based quiet region {index} among the longest 8'
        metrics.extend([_metric('quiet_start', start, 's', QUIET_FILTER, scope),
                        _metric('quiet_end', end, 's', QUIET_FILTER, scope)])
    return metrics


def _source(unit, inp, wav, info):
    return dict(recording_unit_id=unit['recording_unit_id'], recording_version=unit['recording_version'],
        audio_sha256=sha256(wav).hexdigest(), input_sha256=digest(inp), segment_id=unit['segment_id'],
        spoken_text_sha256=digest(inp['spoken_text']), duration_seconds=info.duration_seconds,
        pcm=dict(sample_rate=info.sample_rate, channels=info.channels, sample_width=info.sample_width))


def previous_take(unit):
    """Only carry the previous take's own measurements, never nested history or grants."""
    report = unit.get('narration_review')
    if not report or 'grant_id' in unit:
        return None
    if (report['sha256'] != digest({k: v for k, v in report.items() if k != 'sha256'})
            or any(report['source'][key] != unit[key] for key in
                   ('audio_sha256', 'recording_unit_id', 'recording_version', 'segment_id'))):
        raise ServiceError('candidate_narration_review_changed', 409)
    return dict(source=report['source'], skill_sha256=report['skill_sha256'],
                objective=[row for row in report['result']['objective'] if row['candidate'] == 'X'])


def screen(state, unit, inp, wav, info, *, timeout=None, reuse=None):
    """X is the current take. Y is available only for a matched same-script re-recording."""
    skill = state['narration_skill']
    source = _source(unit, inp, wav, info)
    rows = [_metric('duration', info.duration_seconds, 's', 'PCM sample count')]
    status = 'duration_only'
    if (reuse and reuse['skill_sha256'] == skill['sha256'] and all(
            reuse['source'][key] == source[key] for key in ('audio_sha256', 'input_sha256', 'recording_version'))):
        rows = reuse['objective']
        status = 'retained'
    elif timeout and timeout > 0:
        try:
            rows.extend(_measure(wav, info.duration_seconds, min(timeout, 15)))
            status = 'measured'
        except subprocess.TimeoutExpired:
            status = 'measurement_timeout'
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            # Recoverable instrumentation failure must not charge another synthesis.
            status = 'measurement_unavailable'
    prior = unit.get('prior_measurement')
    baseline = None
    if (prior and prior['skill_sha256'] == skill['sha256'] and all(
            prior['source'][key] == source[key] for key in ('segment_id', 'spoken_text_sha256', 'pcm'))):
        baseline = prior['source']
        rows.extend(dict(row, candidate='Y') for row in prior['objective'])
    result = dict(schema=RESULT_SCHEMA, case_id=unit['recording_unit_id'], skill_version=skill['skill_version'],
        mode='objective_only', reason='No calibrated native audio route was used. Measurements only.',
        evaluator=None, objective=rows, rounds=[], verdict=None)
    report = dict(skill_sha256=skill['sha256'], source=source, baseline=baseline,
                  measurement_status=status, result=result)
    return dict(report, sha256=digest(report))


def verify(state, unit, inp, wav, info):
    if 'narration_skill' not in state and 'narration_skill_binding' not in state:
        return
    binding = evaluation_skills.validate_binding(state.get('narration_skill_binding'), expected_skill_id=SKILL_ID)
    report = unit.get('narration_review')
    if (not report or report.get('sha256') != digest({k: v for k, v in report.items() if k != 'sha256'})
            or report.get('skill_sha256') != binding['sha256']
            or state.get('narration_skill', {}).get('sha256') != binding['sha256']
            or report.get('result', {}).get('mode') != 'objective_only'
            or report['result'].get('verdict') is not None or report['result'].get('rounds') != []
            or report['result'].get('evaluator') is not None
            or report.get('source') != _source(unit, inp, wav, info)):
        raise ServiceError('candidate_narration_review_changed', 409)
