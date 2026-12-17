"""Classify staged-production preview observations against frozen evidence."""

from copy import deepcopy
import math
import re

from agent_service.contracts import ServiceError, digest

from .hyperframes_film_limits import FPS


ENVIRONMENT_FAILURES = frozenset({
    'production_workspace_preview_unavailable',
    'production_workspace_preview_not_admitted',
    'film_renderer_unavailable',
    'hyperframes_film_not_admitted',
    'production_shot_preview_timed_out',
    'visual_sampling_formal_decoder_unavailable',
    'service_unavailable',
    'worker_unavailable',
    'lease_expired',
})
_TERMINAL = frozenset({'completed', 'failed', 'timed_out', 'cancelled', 'needs_input'})
_CHECK_STATUSES = frozenset({'passed', 'needs_revision', 'insufficient_evidence', 'technique_infeasible'})
_ACTIONS = {
    'pending': 'wait',
    'cancelled': 'none',
    'environment_failure': 'retry_preview',
    'insufficient_evidence': 'observe_remaining_beats',
    'needs_revision': 'revise_module',
    'technique_infeasible': 'refine_plan',
    'passed': 'continue',
}


def _require(condition, code='staged_preview_binding_invalid'):
    if not condition:
        raise ServiceError(code, 409)


def _sha(value):
    return type(value) is str and bool(re.fullmatch('[0-9a-f]{64}', value))


def _identified(value):
    return type(value) is str and bool(value)


def _seconds(value):
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _sealed(body):
    return dict(body, sha256=digest(body))


def _verify_seal(value):
    _require(type(value) is dict and _sha(value.get('sha256'))
             and value['sha256'] == digest({key: item for key, item in value.items() if key != 'sha256'}))


def freeze_preview_beats(scene_adaptation, storyboard):
    """Project one verifiable beat per timed storyboard shot onto its adopted scene."""
    scenes, shots = scene_adaptation['scenes'], storyboard['shots']
    by_shot = {row['shot_id']: row for row in shots}
    roster, seen_shots, seen_beats = {}, set(), set()
    _require(len(by_shot) == len(shots))
    for scene in scenes:
        scene_id = scene['project_scene_id']
        start, end = scene['start_seconds'], scene['end_seconds']
        _require(_identified(scene_id) and scene_id not in roster and _seconds(start) and _seconds(end) and start < end)
        beats = []
        for shot_id in scene['shot_ids']:
            shot = by_shot.get(shot_id)
            _require(shot is not None and shot_id not in seen_shots and shot['segment_id'] == scene['segment_id'])
            cue = shot['cue']
            _require(cue['id'] not in seen_beats and start <= shot['start_seconds'] <= cue['at_seconds']
                     < shot['end_seconds'] <= end)
            beats.append(dict(beat_id=cue['id'], shot_id=shot_id, segment_id=scene['segment_id'],
                start_fraction=(shot['start_seconds'] - start) / (end - start),
                end_fraction=(shot['end_seconds'] - start) / (end - start),
                cue_fraction=(cue['at_seconds'] - start) / (end - start),
                cue_excerpt=cue.get('excerpt', '')[:160], technique_priority=shot['technique_priority'],
                visual_relation=shot.get('visual_relation')))
            seen_shots.add(shot_id)
            seen_beats.add(cue['id'])
        _require(bool(beats))
        roster[scene_id] = beats
    _require(seen_shots == set(by_shot))
    return roster


def freeze_silent_preview_beats(handoff, storyboard):
    """Place visual beats on the exact scene frame clock."""
    by_shot = {row['shot_id']: row for row in storyboard['shots']}
    roster = {}
    for scene in handoff['scenes']:
        scene_id = scene['project_scene_id']
        duration = scene['end_frame'] - scene['start_frame']
        beats = []
        for shot_id in scene['shot_ids']:
            shot = by_shot[shot_id]
            clock = handoff['shot_clock'][shot_id]
            offset = clock['scene_start_frame']
            for beat in clock['visual_beats']:
                cue_frame = min((cue['frame'] for cue in clock['cues'] if cue['beat_id'] == beat['id']),
                                default=beat['start_frame'])
                beats.append(dict(beat_id=f"{shot_id}/{beat['id']}", shot_id=shot_id,
                    segment_id=scene['segment_id'], start_fraction=(offset + beat['start_frame']) / duration,
                    end_fraction=(offset + beat['end_frame']) / duration, cue_fraction=(offset + cue_frame) / duration,
                    cue_kind='visual', cue_excerpt=beat['description'][:160],
                    technique_priority=shot['technique_priority'], visual_relation=shot['visual_relation']))
        roster[scene_id] = beats
    return roster


def staged_beats(run):
    if 'staged_review' in run:
        return run['staged_review']['beats']
    adaptation = (run.get('frozen', {}).get('joint_plan') or {}).get('scene_adaptation') or {}
    if adaptation.get('storyboard_shots') and run.get('rendering_route', {}).get('scenes'):
        return freeze_preview_beats(adaptation, {'shots': adaptation['storyboard_shots']})
    return {}


def preview_binding(run, index, *, module=None):
    """Use the stopped module package and the admitted option it actually selected."""
    staged = run.get('staged_review')
    if staged is None:
        return None
    item = run['items'][index]
    actual = item if module is None else module
    scene_id = item['scene_id']
    film_scene, route = run['film']['scenes'][index], run['rendering_route']['scenes'][index]
    selection = [option for option in route['choices']['options'] if option['engine'] == actual['module_engine']]
    _require(scene_id == film_scene['scene_id'] == route['scene_id']
             and staged['candidate_version_id'] == run['joint_plan_version_id'] and len(selection) == 1
             and digest(route['choices']) == route['choices_sha256']
             and _sha(run['film_sha256']) and _sha(actual.get('module_sha256'))
             and _sha(actual.get('module_package_sha256')) and _identified(actual.get('module_version_id')))
    start_frame = round(film_scene['start_seconds'] * FPS)
    end_frame = round(film_scene['end_seconds'] * FPS)
    _require(start_frame < end_frame and bool(staged['beats'].get(scene_id)))
    body = dict(candidate_version_id=staged['candidate_version_id'], run_id=run['id'],
        film_sha256=run['film_sha256'], scene_id=scene_id, module_version_id=actual['module_version_id'],
        module_sha256=actual['module_sha256'], package_sha256=actual['module_package_sha256'],
        selected_engine=actual['module_engine'], selected_option_sha256=digest(selection[0]),
        rendering_configuration_sha256=run['rendering_route'].get('configuration_sha256'),
        frame_scope='planned_shot_fractions_on_frozen_film_clock',
        start_frame=start_frame, end_frame=end_frame, beats=deepcopy(staged['beats'][scene_id]))
    if run.get('production_timeline_sha256'):
        body['production_timeline_sha256'] = run['production_timeline_sha256']
    return _sealed(body)


def required_beat_checks(binding, visual_relation, available, *, clip_start_frame):
    """Fit beat-specific checks in the existing authenticated reviewer contract."""
    _verify_seal(binding)
    rows = sorted(binding['beats'], key=lambda beat: beat['technique_priority'] != 'key')[:max(0, available)]
    duration = binding['end_frame'] - binding['start_frame']
    checks, ids = [], {}
    for index, beat in enumerate(rows, 1):
        identity = 'staged_beat_' + str(index)
        first = (binding['start_frame'] + beat['start_fraction'] * duration - clip_start_frame) / FPS
        end = (binding['start_frame'] + beat['end_fraction'] * duration - clip_start_frame) / FPS
        cue = (binding['start_frame'] + beat['cue_fraction'] * duration - clip_start_frame) / FPS
        relation = beat.get('visual_relation') or visual_relation
        cue_label = '视觉节拍' if beat.get('cue_kind') == 'visual' else '旁白提示'
        description = (f'核对镜头 {beat["shot_id"]} 的可见变化。只使用当前片段 {first:.6f} 秒起、{end:.6f} 秒前的帧。'
                       f'计划提示点在片段第 {cue:.6f} 秒。'
                       f'{cue_label}为「{beat["cue_excerpt"]}」。画面关系为「{relation[:800]}」。'
                       '仅当所引帧足以核对该镜头的变化时确认。')
        checks.append(dict(id=identity, description=description))
        ids[identity] = beat['beat_id']
    for index, beat in enumerate(rows, 1):
        if len(checks) >= available:
            break
        if beat['technique_priority'] != 'key':
            continue
        identity = 'staged_technique_' + str(index)
        description = (checks[index - 1]['description']
            + f' 另行检查已选 {binding["selected_engine"]} 方案能否表达该节拍。'
              '只有画面能明确验证必须换选型或重做分镜，才填 needs_revision。'
              '若模块内可以修正则填 passed，判断不清则填 insufficient_evidence。')
        checks.append(dict(id=identity, description=description))
        ids[identity] = beat['beat_id']
    return checks, ids


def _bound_preview(binding, preview):
    return (preview.get('staged_review_binding_sha256') == binding['sha256']
            and preview.get('run_id') == binding['run_id']
            and preview.get('original_film_sha256') == binding['film_sha256']
            and preview.get('scene_id') == binding['scene_id']
            and preview.get('version_id') == binding['module_version_id'])


def preview_evidence(binding, preview):
    """Capture the verified, currently sampled preview frames for an adjudication."""
    _verify_seal(binding)
    if not _bound_preview(binding, preview) or preview.get('status') != 'completed' or preview.get('stop_proven') is not True:
        return None
    clip = preview.get('clip') or {}
    manifest = preview.get('snapshot_manifest') or {}
    review = (preview.get('review_progress') or {}).get('clip') or {}
    preview_id, snapshot, media = preview.get('id'), preview.get('snapshot_sha256'), clip.get('sha256')
    if (not _identified(preview_id) or not _sha(snapshot) or not _sha(media)
            or manifest.get('snapshot_sha256') != snapshot or clip.get('source_sha256') != snapshot
            or manifest.get('production_run_id') != binding['run_id'] or clip.get('run_id') != binding['run_id']
            or manifest.get('film_sha256') != binding['film_sha256'] or manifest.get('scene_id') != binding['scene_id']
            or manifest.get('shot_start_frame') != binding['start_frame']
            or manifest.get('shot_end_frame') != binding['end_frame']
            or clip.get('version_id') != preview_id or review.get('state') != 'completed'
            or review.get('stop_proven') is not True
            or review.get('source') != dict(run_id=binding['run_id'], version_id=preview_id, sha256=media)
            or not _sha(review.get('input_sha256')) or not _sha(review.get('sampling_manifest_sha256'))
            or not _sha(review.get('model_frame_receipt_sha256'))):
        return None
    sources = [row for row in manifest.get('sources', []) if row.get('scene_id') == binding['scene_id']]
    if len(sources) != 1 or sources[0].get('package_sha256') != binding['package_sha256']:
        return None
    incoming = (manifest.get('incoming_transition') or {}).get('end_frame', 0)
    window = manifest.get('frame_window') or {}
    if (type(incoming) is not int or type(window.get('start_frame')) is not int
            or window.get('end_frame') != binding['end_frame'] or window['start_frame'] > binding['start_frame']
            or clip.get('offset_seconds') != window['start_frame'] / FPS
            or clip.get('duration_seconds') != (window['end_frame'] - window['start_frame']) / FPS):
        return None
    frames = []
    for frame in review.get('frames', []):
        identity, timestamp = frame.get('frame_id'), frame.get('absolute_seconds')
        if not _identified(identity) or not _seconds(timestamp) or not _sha(frame.get('sha256')):
            return None
        if round(max(incoming, binding['start_frame']) / FPS, 9) <= timestamp < round(binding['end_frame'] / FPS, 9):
            frames.append(dict(frame_id=identity, absolute_seconds=timestamp, sha256=frame['sha256']))
    if len({frame['frame_id'] for frame in frames}) != len(frames):
        return None
    return _sealed(dict(binding_sha256=binding['sha256'], source_kind='preview', source_id=preview_id,
        snapshot_sha256=snapshot, media_sha256=media, sampling_manifest_sha256=review['sampling_manifest_sha256'],
        model_frame_receipt_sha256=review['model_frame_receipt_sha256'],
        review_input_sha256=review['input_sha256'], frames=frames))


def classify_preview(binding, preview, *, beat_checks=()):
    _verify_seal(binding)
    if not _bound_preview(binding, preview):
        return classify_beat_evidence(binding, None)
    status = preview.get('status')
    if status not in _TERMINAL:
        return classify_beat_evidence(binding, None, missing_status='pending')
    if status == 'cancelled' and preview.get('stop_proven') is True:
        return classify_beat_evidence(binding, None, missing_status='cancelled')
    if (status in {'failed', 'timed_out'} and preview.get('stop_proven') is True
            and preview.get('error') in ENVIRONMENT_FAILURES):
        return classify_beat_evidence(binding, None, missing_status='environment_failure')
    return classify_beat_evidence(binding, preview_evidence(binding, preview), beat_checks=beat_checks)


def assess_preview(binding, preview):
    receipt = preview_evidence(binding, preview)
    review = (preview.get('review_progress') or {}).get('clip') or {}
    check_ids = preview.get('staged_beat_check_ids') or {}
    checks = []
    if receipt is not None:
        reported = {row['id']: row for row in review.get('visual_checks', ()) if row.get('id') in check_ids}
        for identity, report in reported.items():
            if not identity.startswith('staged_beat_'):
                continue
            technique_id = identity.replace('staged_beat_', 'staged_technique_', 1)
            technique = reported.get(technique_id)
            status, frames, reason = report['status'], report['frame_ids'], report['reason']
            if (status == 'needs_revision' and technique and technique['status'] == 'needs_revision'
                    and check_ids[technique_id] == check_ids[identity]):
                status, frames, reason = ('technique_infeasible',
                    list(dict.fromkeys([*frames, *technique['frame_ids']])), technique['reason'])
            checks.append(dict(beat_id=check_ids[identity], evidence_sha256=receipt['sha256'],
                status=status, frame_ids=frames, reason=reason))
    assessment = classify_preview(binding, preview, beat_checks=checks)
    return dict(assessment, candidate_version_id=binding['candidate_version_id'], scene_id=binding['scene_id'],
                preview_id=preview['id'], error=preview.get('error')), receipt


def classify_beat_evidence(binding, evidence, *, beat_checks=(), missing_status='insufficient_evidence'):
    """Apply explicit adjudications to authenticated observations from a preview or draft."""
    _verify_seal(binding)
    frames, validated = {}, {}
    if evidence is not None:
        _verify_seal(evidence)
        _require(evidence['binding_sha256'] == binding['sha256'], 'staged_preview_evidence_changed')
        frames = {frame['frame_id']: frame['absolute_seconds'] for frame in evidence['frames']}
    known = {beat['beat_id'] for beat in binding['beats']}
    for check in beat_checks:
        if evidence is None:
            break
        _require(type(check) is dict and set(check) == {'beat_id', 'evidence_sha256', 'status', 'frame_ids', 'reason'}
                 and check['beat_id'] in known and check['beat_id'] not in validated
                 and check['evidence_sha256'] == evidence['sha256'] and check['status'] in _CHECK_STATUSES
                 and _identified(check['reason']) and len(check['reason']) <= 1500
                 and type(check['frame_ids']) is list and all(_identified(identity) for identity in check['frame_ids'])
                 and len(set(check['frame_ids'])) == len(check['frame_ids']),
                 'staged_preview_beat_check_invalid')
        validated[check['beat_id']] = check
    beats = []
    start = binding['start_frame'] / FPS
    duration = (binding['end_frame'] - binding['start_frame']) / FPS
    for beat in binding['beats']:
        beat_id = beat['beat_id']
        lower = round(start + beat['start_fraction'] * duration, 9)
        upper = round(start + beat['end_fraction'] * duration, 9)
        sampled = [identity for identity, timestamp in frames.items() if lower <= timestamp < upper]
        decision = validated.get(beat_id)
        accepted = (decision is not None and decision['frame_ids']
                    and all(identity in sampled for identity in decision['frame_ids']))
        status = decision['status'] if accepted else 'insufficient_evidence'
        beats.append(dict(beat_id=beat_id, shot_id=beat['shot_id'], beat_status=status,
            sampled=bool(sampled), sampled_frame_ids=sampled,
            evidence_frame_ids=deepcopy(decision['frame_ids']) if accepted else [],
            reason=decision['reason'] if accepted else None))
    statuses = {beat['beat_status'] for beat in beats}
    if evidence is None:
        status = missing_status
    else:
        status = next(value for value in ('technique_infeasible', 'needs_revision', 'insufficient_evidence', 'passed')
                      if value in statuses)
    return dict(status=status, action=_ACTIONS[status], binding_sha256=binding['sha256'],
                selected_engine=binding['selected_engine'], selected_option_sha256=binding['selected_option_sha256'],
                module_version_id=binding['module_version_id'],
                evidence_sha256=evidence['sha256'] if evidence is not None else None, beats=beats)
