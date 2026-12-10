"""Supplement staged preview evidence from the actual reviewed draft frames."""

from copy import deepcopy
import json

from agent_service.contracts import digest
from agent_service.profiles import video_animation_review as visual

from .hyperframes_film_limits import FPS
from .hyperframes_film_snapshot import decode_film_execution_snapshot
from .production_sequence_store import require
from .staged_preview_evidence import _sealed, classify_beat_evidence, preview_binding


def freeze_draft_beats(db, context, snapshot):
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'production_runs' not in tables:
        return None
    source = context['source']
    saved = db.execute('SELECT document FROM production_runs WHERE id=? AND owner=? AND project_id=?',
        (source['run_id'], context['owner'], context['project_id'])).fetchone()
    run = json.loads(saved[0]) if saved else {}
    staged = run.get('staged_review') or {}
    if not staged or run.get('draft_render_id') != source['version_id']:
        return None
    require(run['status'] == 'completed' and run['film_sha256'] == context['film_sha256']
            and run['film'] == context['film'] and snapshot['clock']['fps'] == FPS
            and run.get('render_snapshot_sha256') == context['snapshot_sha256'] == snapshot['sha256']
            and run['module_targets'] == context['module_targets']
            and [item['module_version_id'] for item in run['items']] == context['module_version_ids']
            and [item['module_package_sha256'] for item in run['items']]
                == [module['package_sha256'] for module in context['modules']]
            and all(snapshot['module_sha256'].get(target['module_id']) == item['module_sha256']
                for target, item in zip(run['module_targets'], run['items'], strict=True)),
            'staged_draft_binding_invalid', 409)
    outstanding = {(beat['scene_id'], beat['beat_id']) for beat in staged.get('outstanding', ())}
    if not outstanding:
        return None
    files = decode_film_execution_snapshot(snapshot, expected_snapshot_sha256=snapshot['sha256'],
        runtime_fingerprint=snapshot['runtime_fingerprint'], trusted_host_sha256=snapshot['trusted_host_sha256'],
        image=snapshot['image'])
    project = json.loads(files['project/manifest.json'])
    starts, ends = {}, {}
    for boundary in project['boundaries']:
        if transition := boundary['transition']:
            starts[boundary['to_scene_id']] = transition['end_frame']
            ends[boundary['from_scene_id']] = transition['start_frame']
    scopes = []
    for index in range(len(run['items'])):
        binding = preview_binding(run, index)
        scene = binding['scene_id']
        beats = [beat['beat_id'] for beat in binding['beats'] if (scene, beat['beat_id']) in outstanding]
        if beats:
            scopes.append(dict(binding=binding, pending=beats,
                first_frame=starts.get(scene, binding['start_frame']),
                end_frame=ends.get(scene, binding['end_frame'])))
    return dict(candidate_version_id=run['joint_plan_version_id'], scopes=scopes)


def _available_frames(scope, beat, frames):
    binding = scope['binding']
    first, duration = binding['start_frame'], binding['end_frame'] - binding['start_frame']
    lower = round(max(scope['first_frame'], first + duration * beat['start_fraction']) / FPS, 9)
    upper = round(min(scope['end_frame'], first + duration * beat['end_fraction']) / FPS, 9)
    return [row for row in frames if lower <= row['time_seconds'] < upper]


def draft_checks(context, frames, scheduled):
    checks, assignments = [], {}
    for scope in (context.get('staged_draft_beats') or {}).get('scopes', ()):
        binding = scope['binding']
        for beat in binding['beats']:
            key = binding['scene_id'], beat['beat_id']
            if beat['beat_id'] not in scope['pending'] or key in scheduled:
                continue
            available = _available_frames(scope, beat, frames)
            if not available:
                continue
            identity = 'staged_draft_' + str(len(checks) + 1)
            reference = '、'.join(row['frame_id'] for row in available)
            relation = beat.get('visual_relation') or beat['cue_excerpt']
            description = (f'检验镜头 {beat["shot_id"]} 的视觉节拍。只引用以下本镜独立画面：{reference}。'
                           f'画面关系为「{relation[:720]}」。画面不足时记录证据不足。')
            checks.append(dict(id=identity, description=description))
            assignments[identity] = (binding, beat['beat_id'], available)
            scheduled.add(key)
            if len(checks) == 8:
                return checks, assignments
    return checks, assignments


def adjudicate_draft_batch(context, document, review, manifest_sha256, model_sha256, scheduled):
    frames = document['observation']['frames']
    checks, assignments = draft_checks(context, frames, scheduled)
    evidence = []
    if not assignments:
        return evidence
    require(checks == document.get('required_visual_checks'), 'staged_draft_check_changed', 409)
    reports = {row['id']: row for row in visual.validate_visual_checks(
        review.get('visual_checks'), {frame['frame_id'] for frame in frames}, checks)}
    for identity, (binding, beat_id, available) in assignments.items():
        receipt = _sealed(dict(binding_sha256=binding['sha256'], source_kind='draft',
            source_id=context['source']['version_id'], media_sha256=context['source']['sha256'],
            snapshot_sha256=context['snapshot_sha256'], sampling_manifest_sha256=manifest_sha256,
            model_frame_receipt_sha256=model_sha256, review_input_sha256=digest(document),
            frames=[dict(frame_id=row['frame_id'], absolute_seconds=row['time_seconds'], sha256=row['sha256'])
                    for row in available]))
        report = reports[identity]
        decision = dict(beat_id=beat_id, evidence_sha256=receipt['sha256'], status=report['status'],
                        frame_ids=report['frame_ids'], reason=report['reason'])
        assessment = classify_beat_evidence(binding, receipt, beat_checks=[decision])
        beat = next(row for row in assessment['beats'] if row['beat_id'] == beat_id)
        evidence.append(dict(candidate_version_id=binding['candidate_version_id'], scene_id=binding['scene_id'],
            module_version_id=binding['module_version_id'], selected_engine=binding['selected_engine'],
            selected_option_sha256=binding['selected_option_sha256'], beat=beat, receipt=receipt))
    return evidence


def draft_beat_result(context, evidence):
    staged = context['staged_draft_beats']
    passed = {(row['scene_id'], row['beat']['beat_id']) for row in evidence if row['beat']['beat_status'] == 'passed'}
    outstanding = [dict(scene_id=scope['binding']['scene_id'], beat_id=beat_id)
        for scope in staged['scopes'] for beat_id in scope['pending']
        if (scope['binding']['scene_id'], beat_id) not in passed]
    return dict(candidate_version_id=staged['candidate_version_id'], source=deepcopy(context['source']),
        scope='sampled_visual_frames', evidence=evidence, outstanding=outstanding)
