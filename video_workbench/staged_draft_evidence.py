"""Supplement staged preview evidence from the actual reviewed draft frames."""

from copy import deepcopy
import json
import math

from agent_service.contracts import ServiceError, digest
from agent_service.profiles import video_animation_review as visual

from .hyperframes_film_limits import FPS
from .hyperframes_film_snapshot import decode_film_execution_snapshot
from .production_sequence_store import require
from .staged_preview_evidence import (
    _sealed, _verify_seal, assess_preview, classify_beat_evidence, preview_binding,
)


def _table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def observed_previews(db, run, bindings):
    """Recheck the saved observation for the version actually used by the run."""
    checked = {}
    if not _table(db, 'production_shot_previews'):
        return checked
    for item, binding in zip(run['items'], bindings, strict=True):
        attempt = item.get('shot_preview') or {}
        for identity in (attempt.get('revised_preview_id'), attempt.get('preview_id')):
            if not identity:
                continue
            row = db.execute('SELECT document FROM production_shot_previews WHERE id=? AND owner=? AND run_id=?',
                (identity, run['owner'], run['id'])).fetchone()
            if row is None:
                continue
            assessment, receipt = assess_preview(binding, json.loads(row[0]))
            if receipt is not None:
                checked[binding['scene_id']] = assessment
                break
    return checked


def freeze_draft_beats(db, context, snapshot):
    if not _table(db, 'production_runs'):
        return None
    source = context['source']
    saved = db.execute('SELECT document FROM production_runs WHERE id=? AND owner=? AND project_id=?',
        (source['run_id'], context['owner'], context['project_id'])).fetchone()
    run = json.loads(saved[0]) if saved else {}
    staged = run.get('staged_review') or {}
    if not staged:
        return None
    original = run.get('draft_render_id') == source['version_id']
    require(run['status'] == 'completed' and run['film_sha256'] == context['film_sha256']
            and run['film'] == context['film'] and snapshot['clock']['fps'] == FPS
            and context['snapshot_sha256'] == snapshot['sha256']
            and run['module_targets'] == context['module_targets']
            and len(run['items']) == len(context['modules']) == len(context['module_version_ids']),
            'staged_draft_binding_invalid', 409)
    selected = []
    for target, item, version, module in zip(run['module_targets'], run['items'], context['module_version_ids'],
                                            context['modules'], strict=True):
        checksum = snapshot['module_sha256'].get(target['module_id'])
        if original:
            require(run.get('render_snapshot_sha256') == snapshot['sha256']
                and version == item['module_version_id'] and module['package_sha256'] == item['module_package_sha256']
                and checksum == item['module_sha256'], 'staged_draft_binding_invalid', 409)
        else:
            require(module['version_id'] == version and module['module_sha256'] == checksum,
                    'staged_draft_binding_invalid', 409)
        selected.append(dict(module_version_id=version, module_sha256=checksum,
            module_package_sha256=module['package_sha256'], module_engine=module.get('module_engine', item['module_engine'])))
    bindings = [preview_binding(run, index, module=module) for index, module in enumerate(selected)]
    previews = observed_previews(db, run, bindings) if original else {}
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
    for binding in bindings:
        scene = binding['scene_id']
        observed = previews.get(scene, {}).get('beats', [])
        resolved = {row['beat_id'] for row in observed if row['beat_status'] in {'passed', 'technique_infeasible'}}
        pending = [beat['beat_id'] for beat in binding['beats'] if beat['beat_id'] not in resolved]
        scopes.append(dict(binding=binding, pending=pending, preview_beats=observed,
            first_frame=starts.get(scene, binding['start_frame']),
            end_frame=ends.get(scene, binding['end_frame'])))
    frozen = dict(candidate_version_id=run['joint_plan_version_id'], scopes=scopes)
    if original and (run.get('manual_revision_selections') or any(
            (item.get('shot_preview') or {}).get('manual_selection_sha256') for item in run['items'])):
        from .production_revision_selection import selected_indices
        frozen['manual_selections'] = selected_indices(run)
        require(bool(frozen['manual_selections']), 'staged_draft_binding_invalid', 409)
    return frozen


def _available_frames(scope, beat, frames):
    binding = scope['binding']
    first, duration = binding['start_frame'], binding['end_frame'] - binding['start_frame']
    lower = round(max(scope['first_frame'], first + duration * beat['start_fraction']) / FPS, 9)
    upper = round(min(scope['end_frame'], first + duration * beat['end_fraction']) / FPS, 9)
    return [row for row in frames if lower <= row['time_seconds'] < upper]


def add_beat_sampling_windows(timeline, staged):
    """Prefer actual frames inside unverified beat windows within the sampler's budget."""
    from .formal_timeline_sampling import MAX_FRAMES, timeline_selection

    result = deepcopy(timeline)
    windows = result['state_windows']
    samples = set(timeline_selection(result))
    horizon = MAX_FRAMES - 4 * len(timeline['shots'])
    for scope in staged['scopes']:
        binding = scope['binding']
        first = binding['start_frame']
        duration = binding['end_frame'] - first
        for beat in binding['beats']:
            if beat['beat_id'] not in scope['pending']:
                continue
            start = max(scope['first_frame'], math.ceil(round(first + duration * beat['start_fraction'], 9)))
            end = min(scope['end_frame'], math.ceil(round(first + duration * beat['end_fraction'], 9)))
            if start >= end:
                continue
            proposed = {start, (start + end - 1) // 2, end - 1}
            if len(windows) < MAX_FRAMES and len(samples | proposed) <= horizon:
                identity = 'beat-' + digest(dict(scene=binding['scene_id'], beat=beat['beat_id']))[:32]
                windows.append(dict(window_id=identity, shot_id=binding['scene_id'], start_frame=start, end_frame=end))
                samples.update(proposed)
    return result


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
            technique = None
            if beat.get('technique_priority') == 'key' and len(checks) < 7:
                technique = identity + '_technique'
            checks.append(dict(id=identity, description=description))
            if technique:
                checks.append(dict(id=technique, description=description
                    + f' 另检查实际选用的 {binding["selected_engine"]} 能否表达该节拍。'
                      '只有画面明确证明按冻结策划必须换选型或重做分镜时才判定 needs_revision。'
                      '可在同一选型下改画面时判定 passed，画面不足时保留 insufficient_evidence。'))
            assignments[identity] = (binding, beat['beat_id'], available, technique)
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
    for identity, (binding, beat_id, available, technique_id) in assignments.items():
        receipt = _sealed(dict(binding_sha256=binding['sha256'], source_kind='draft',
            source_id=context['source']['version_id'], media_sha256=context['source']['sha256'],
            snapshot_sha256=context['snapshot_sha256'], sampling_manifest_sha256=manifest_sha256,
            model_frame_receipt_sha256=model_sha256, review_input_sha256=digest(document),
            frames=[dict(frame_id=row['frame_id'], absolute_seconds=row['time_seconds'], sha256=row['sha256'])
                    for row in available]))
        report = reports[identity]
        technique = reports.get(technique_id)
        if report['status'] == 'needs_revision' and technique and technique['status'] == 'needs_revision':
            report = dict(status='technique_infeasible', reason=technique['reason'],
                frame_ids=list(dict.fromkeys([*report['frame_ids'], *technique['frame_ids']])))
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
    return _sealed(dict(candidate_version_id=staged['candidate_version_id'], source=deepcopy(context['source']),
        snapshot_sha256=context['snapshot_sha256'], scope='sampled_visual_frames',
        evidence=evidence, outstanding=outstanding))


def checked_draft_beats(review, scope, source, snapshot_sha256):
    """Credit only bounded, referenced observations for this render and its exact module."""
    try:
        _verify_seal(review)
        require(review['source'] == source and review['snapshot_sha256'] == snapshot_sha256
                and review['candidate_version_id'] == scope['binding']['candidate_version_id'])
        binding = scope['binding']
        accepted = {}
        for row in review['evidence']:
            if row['scene_id'] != binding['scene_id']:
                continue
            beat, receipt = row['beat'], row['receipt']
            require(row['module_version_id'] == binding['module_version_id']
                    and row['selected_option_sha256'] == binding['selected_option_sha256']
                    and row['selected_engine'] == binding['selected_engine']
                    and receipt['source_kind'] == 'draft' and receipt['source_id'] == source['version_id']
                    and receipt['media_sha256'] == source['sha256']
                    and receipt['snapshot_sha256'] == snapshot_sha256)
            identity = beat['beat_id']
            require(identity in scope['pending'] and identity not in accepted)
            scoped = next(row for row in binding['beats'] if row['beat_id'] == identity)
            allowed = _available_frames(scope, scoped, [dict(frame, time_seconds=frame['absolute_seconds'])
                for frame in receipt['frames']])
            require(len(allowed) == len(receipt['frames']))
            if beat['beat_status'] != 'insufficient_evidence':
                check = dict(beat_id=identity, evidence_sha256=receipt['sha256'], status=beat['beat_status'],
                             frame_ids=beat['evidence_frame_ids'], reason=beat['reason'])
                resolution = classify_beat_evidence(binding, receipt, beat_checks=[check])
                require(beat == next(row for row in resolution['beats'] if row['beat_id'] == identity))
            accepted[identity] = beat
        return accepted
    except (ServiceError, KeyError, TypeError, StopIteration):
        return {}


def delivery_beat_status(db, run, source, refinements):
    """Resolve final beat coverage without promoting failed or stale review results."""
    staged = run.get('staged_review')
    if not staged:
        return None
    original = source['version_id'] == run.get('draft_render_id')
    snapshot_sha256 = None
    if _table(db, 'film_render_operations'):
        row = db.execute('SELECT document FROM film_render_operations WHERE id=? AND owner=? AND project_id=?',
            (source['version_id'], run['owner'], run['project_id'])).fetchone()
        operation = json.loads(row[0]) if row else {}
        request = operation.get('request') or {}
        if (operation.get('status') == 'completed' and operation.get('stop_proven') is True
                and operation.get('cancel_requested') is not True
                and (operation.get('result') or {}).get('sha256') == source['sha256']
                and source['run_id'] == run['id']
                and request.get('production_run_id') == run['id']
                and request.get('film_sha256') == run['film_sha256']
                and request.get('module_targets') == run['module_targets']
                and (not original or operation.get('snapshot_sha256') == run['render_snapshot_sha256']
                    and request.get('module_version_ids') == [item['module_version_id'] for item in run['items']])):
            snapshot_sha256 = operation.get('snapshot_sha256')
    reviews = refinements.delivery_observations(run['owner'], run['project_id'], source) if refinements else []
    previews = observed_previews(db, run, [preview_binding(run, index) for index in range(len(run['items']))]) if original else {}
    draft = {}
    for context, review in reviews:
        if (not snapshot_sha256 or context['snapshot_sha256'] != snapshot_sha256
                or context['module_version_ids'] != request['module_version_ids']
                or context['film_sha256'] != run['film_sha256']
                or context['staged_draft_beats']['candidate_version_id'] != run['joint_plan_version_id']):
            continue
        for scope in context['staged_draft_beats']['scopes']:
            beats = draft.setdefault(scope['binding']['scene_id'], {})
            for identity, beat in checked_draft_beats(review, scope, source, snapshot_sha256).items():
                if beat['beat_status'] != 'insufficient_evidence':
                    beats.setdefault(identity, beat)
    outstanding, infeasible = [], []
    for scene_id, beats in staged['beats'].items():
        observed = {row['beat_id']: row for row in previews.get(scene_id, {}).get('beats', [])}
        observed.update(draft.get(scene_id, {}))
        for beat in beats:
            current = observed.get(beat['beat_id']) or {}
            status = current.get('beat_status', 'insufficient_evidence')
            if status == 'passed' and snapshot_sha256:
                continue
            row = dict(scene_id=scene_id, beat_id=beat['beat_id'], shot_id=beat['shot_id'], status=status)
            if current.get('reason'):
                row['reason'] = current['reason']
            (infeasible if status == 'technique_infeasible' else outstanding).append(row)
    return dict(source=source, candidate_version_id=run['joint_plan_version_id'], outstanding=outstanding,
        infeasible=infeasible, eligible=not (outstanding or infeasible))


def require_delivery_beats(db, run, source, refinements=None):
    status = delivery_beat_status(db, run, source, refinements)
    if status is not None and not status['eligible']:
        code = ('production_staged_rendering_selection_infeasible' if status['infeasible']
                else 'production_staged_beat_evidence_pending')
        error = ServiceError(code, 409)
        error.details = status
        raise error
