"""Internal, proof-bound manual selection of a reviewed first correction after redraws."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import time

from agent_service.contracts import ServiceError, digest
from . import production_directed_redraw as redraw
from .creative_film_module_contract import predecessor_from_package
from .production_correction_retry import inspect, require
from .production_creative_revision import action_risk, partition_findings
from .production_preview_choice import compare
from .production_recording_reuse import (
    _bound_module_child, _module_child, _no_orphans, _prefix, _verify_correction_edge,
)
from .production_revision_evidence import revision_issues
from .production_shot_previews import ProductionShotPreviews, _retain_aesthetics, _spatial_review
from .production_shot_sampling import revision_checks
from .staged_preview_evidence import assess_preview, preview_binding, required_beat_checks

HISTORY = 'manual_revision_selections'
SCHEMA = 'video.manual-revision-selection.v1'


def _without(row, *keys):
    return {k: v for k, v in row.items() if k not in keys}


def selected_indices(run):
    """Validate both directions of each selection link before freezing downstream work."""
    marked = [i for i, item in enumerate(run.get('items', ()))
              if 'manual_selection_sha256' in (item.get('shot_preview') or {})]
    rows = run.get(HISTORY, [])
    require(sorted(r['index'] for r in rows) == marked)
    for r in rows:
        item = run['items'][r['index']]
        state = item['shot_preview']
        require(r['schema'] == SCHEMA and r['run_id'] == run['id'] and r['owner'] == run['owner']
                and r['project_id'] == run['project_id'] and r['film_sha256'] == run['film_sha256']
                and r['sha256'] == state['manual_selection_sha256'] == digest(_without(r, 'sha256'))
                and r['proof_sha256'] == digest(_without(r, 'sha256', 'proof_sha256', 'created_at', 'request_id'))
                and r['scene_id'] == item['scene_id'] and r['preview_id'] == state['revised_preview_id']
                and r['version_id'] == state['selected_version_id'] == item['module_version_id']
                and r['operation_id'] == state['correction_operation_id'] == item['module_operation_id']
                and r['package_sha256'] == item['module_package_sha256']
                and r['module_sha256'] == item['module_sha256']
                and r['selected_state_sha256'] == digest(_without(state, 'manual_selection_sha256')))
    return marked


def selection_for(run, index):
    require(index in selected_indices(run))
    return next(r for r in run[HISTORY] if r['index'] == index)


def _accepted_finding(row, issue_id):
    """The only exception is one located minor finding and its own derived recheck."""
    clip = row['review_progress']['clip']
    require(len(clip['issues']) == 1)
    issue = clip['issues'][0]
    require(issue['issue_id'] == issue_id and issue['severity'] == 'minor' and issue['kind'] == 'clarity'
            and issue.get('source', 'ordinary') == 'ordinary' and not action_risk(issue)
            and not any(issue.get(k) for k in ('required', 'check', 'beat_id'))
            and issue.get('technique_priority') != 'key')
    required = row['required_visual_checks']
    beats, ids = required_beat_checks(row['staged_review_binding'], row['visual_relation'], 8 - len(required),
        clip_start_frame=row['snapshot_manifest']['frame_window']['start_frame'])
    checks, anchors = revision_checks(row['review_sampling'], 8 - len(required) - len(beats))
    expected = required + beats + checks
    actual = clip['visual_checks']
    require(required and beats and ids == row['staged_beat_check_ids'] and anchors == row['revision_check_frames']
            and all(k.startswith('revision_pose_') for k in anchors)
            and expected == row['review_intent']['required_visual_checks']
            and len(expected) == len(actual) == len({c['id'] for c in actual})
            and {c['id'] for c in expected} == {c['id'] for c in actual})
    plan = redraw._target(row)
    failed = [c for c in actual if c['status'] != 'passed']
    require(len(failed) == 1 and failed[0]['id'] in anchors and failed[0]['status'] == 'needs_revision')
    harm = {k: v for k, v in clip['aesthetics'].items() if v['status'] == 'visible_harm'}
    require(not harm or (set(harm) == {'composition'}
            and set(harm['composition']['frame_ids']) == set(issue['frame_ids'])))
    return dict(issue=issue, recheck=failed[0], related_aesthetics=harm), plan


def _restore(run, index, previous, entry, first, row):
    """Rebuild the exact failed state sealed before the first redraw, including its negative verdict."""
    required = run['frozen']['scenes'][index]['spatial_review']
    require(required == first['required_visual_checks'] == row['required_visual_checks']
            and row['review_intent']['baseline'] == first['clip']
            and row['review_progress']['comparison']['aligned_frames']
            and row['review_sampling']['frame_indices'] == row['review_intent']['frame_indices'])
    before, _ = assess_preview(first['staged_review_binding'], first)
    after, evidence = assess_preview(row['staged_review_binding'], row)
    require(before == previous['staged_review'] and after == row['staged_review_assessment']
            and evidence and evidence == row['staged_review_evidence']
            and after['status'] == 'passed' and after['action'] == 'continue'
            and before['selected_option_sha256'] == after['selected_option_sha256']
            and after['beats'] and all(b['beat_status'] == 'passed' for b in after['beats']))
    spatial = _spatial_review(row, required)
    require(spatial['status'] == 'passed')
    original, advisory = partition_findings(first['review_progress']['clip']['issues'])
    issues = revision_issues(original, _spatial_review(first, required)['checks'], before['beats'])
    state = _without(previous, 'directed_redraw_key', 'directed_redraw_sha256')
    state.update(advisory_issues=advisory, revision_issues=issues, revision_evidence=entry['prior_evidence'],
                 correction_operation_id=entry['prior_operation_id'], revised_preview_id=row['id'],
                 spatial_review=spatial, revised_staged_review=after, quality_comparison=entry['previous_comparison'])
    _retain_aesthetics(state, row, 'revised_aesthetics')
    require(state['quality_comparison'] == dict(improved=False, reason='原问题未在指定帧复核通过')
            and digest(state) == entry['previous_state_sha256'])
    state.update(status='completed', error=None, selected_version_id=row['version_id'], staged_review=after,
                 directed_redraw_key=previous['directed_redraw_key'],
                 directed_redraw_sha256=previous['directed_redraw_sha256'])
    return state


def _chain(db, run, index, original, service, previous):
    """Prove the original, every rejected correction and the most recent stopped redraw."""
    latest = redraw.receipt_for(run, index, previous)
    entries = [r for r in run[redraw.HISTORY] if r['index'] == index]
    first = redraw._preview(db, run, index, previous['preview_id'], original['version_id'], None)
    require(digest(first) == latest['original_sha256'] and original['version_id'] == previous['original_version_id'])
    key = 'shot-preview:' + first['id'] + ':correction'
    parent, source = original, first
    seen = {original['version_id']}
    versions = [item['module_version_id'] for item in run['items'][:index]]
    for pos, entry in enumerate([*entries, None]):
        request = entry['prior_request_sha256'] if entry else latest['request_sha256']
        child = _bound_module_child(db, run, dict(index=index, key=key, request_sha256=request),
                                    original['configuration_sha256'], revision=True)
        require(child['version_id'] not in seen and child['job_id'] and child['submit_attempted'] is True
                and child['finished_at'] is not None and child['input_sha256'] == digest(child['document']))
        seen.add(child['version_id'])
        evidence = entry['prior_evidence'] if entry else previous['revision_evidence']
        edge = dict(previous, preview_id=source['id'], original_version_id=source['version_id'],
                    revision_evidence=evidence)
        _verify_correction_edge(db, run, index, service, parent, child, edge)
        if pos:
            receipt = entries[pos - 1]
            manifest = child['revision_evidence']
            require(receipt['request_sha256'] == request and receipt['source'] == manifest['source']
                    and receipt['prior_package_sha256'] == child['base_module_reference']['package_sha256']
                    and receipt['evidence'] == [{k: f[k] for k in ('frame_id', 'time_seconds', 'sha256')}
                                                for f in manifest['frames']])
        preview_id = entry['prior_preview_id'] if entry else previous['revised_preview_id']
        row = redraw._preview(db, run, index, preview_id, child['version_id'], first['id'])
        choice = compare(row, first, mandatory=True)
        require(row['project_revision'] == previous['correction_revision'] and row['versions'] == versions + [child['version_id']]
                and row['review_intent']['baseline'] == first['clip'] and choice['improved'] is False)
        if not entry:
            require(child['id'] == previous['correction_operation_id'] and choice == previous['quality_comparison']
                    and row['staged_review_assessment'] == previous['revised_staged_review'])
            return first, selected, candidate, dict(operation_sha256=digest(child), preview_sha256=digest(row))
        require(entry['expected_revision'] == row['project_revision'] and entry['prior_operation_id'] == child['id']
                and entry['prior_operation_sha256'] == digest(child) and entry['prior_version_id'] == child['version_id']
                and entry['prior_preview_sha256'] == digest(row) and entry['previous_comparison'] == choice)
        if not pos:
            selected, candidate = child, row
        key, parent, source = entry['key'], child, row


def verify_selected(db, run, index, original, service):
    """Keep module reuse and export custody verifiable without treating this as an automatic pass."""
    r = selection_for(run, index)
    first, selected, row, last = _chain(db, run, index, original, service, r['previous_state'])
    entry = next(e for e in run[redraw.HISTORY] if e['index'] == index)
    finding, _ = _accepted_finding(row, r['accepted_issue_id'])
    require(selected['id'] == r['operation_id'] and row['id'] == r['preview_id']
            and row['staged_review_binding'] == preview_binding(run, index)
            and last == r['latest_redraw'] and finding == r['accepted_finding']
            and digest(_restore(run, index, r['previous_state'], entry, first, row)) == r['selected_state_sha256'])
    return selected


def _character_calls(runs, db, run, preview_id):
    """Fetch an existing private-host receipt before acquiring the writer lock."""
    if not run.get('art_lock'):
        return None
    entries = [e for e in redraw._history(run) if e['prior_preview_id'] == preview_id]
    require(len(entries) == 1)
    entry = entries[0]
    saved = db.execute('SELECT p.document, o.document FROM production_shot_previews p '
                       'JOIN film_module_operations o ON o.id=? AND o.owner=p.owner '
                       'WHERE p.id=? AND p.owner=? AND p.run_id=?',
                       (entry['prior_operation_id'], preview_id, run['owner'], run['id'])).fetchone()
    require(saved)
    row, child = map(json.loads, saved)
    require(digest(row) == entry['prior_preview_sha256'] and digest(child) == entry['prior_operation_sha256'])
    if row.get('pose_character_receipt') is not None:
        return row['pose_character_receipt']
    client = getattr(getattr(runs._film_service(), 'gateway', None), 'client', None)
    if child['document']['constraints'].get('online_characters') and hasattr(client, 'character_views'):
        try:
            return client.character_views(child['job_id'])
        except ServiceError as exc:
            if exc.status != 404:
                raise
    return None


def _bind(runs, db, run, index, child, row, receipt, prefix):
    """Use the normal package, predecessor and character-call bindings on this transaction."""
    from .canvas_continuity import bind_calls
    service = runs._film_service()
    item = run['items'][index]
    material = service.module_reuse_material(db, run['owner'], child['version_id'])
    version, package, assets = (material[k] for k in ('version', 'package', 'assets'))
    require(version['owner'] == run['owner'] and version['film_sha256'] == run['film_sha256']
            and version['id'] == child['version_id'] and version['operation_id'] == child['id']
            and version['project_id'] == run['project_id'] and version['scene_id'] == item['scene_id']
            and package['input_document'] == child['document'] and digest(package) == version['package_sha256'])
    inherited = (prefix[-2]['assets_sha256'] if index and
                 prefix[-2]['operation_id'] in child.get('resource_dependencies', ()) else {})
    require(all((sha256(assets[k]).hexdigest() if k in assets else inherited.get(k)) == checksum
                for k, checksum in child['document']['assets'].items()))
    predecessor = None
    if index:
        prior = run['items'][index - 1]['module_version_id']
        predecessor = predecessor_from_package(service.module_reuse_material(db, run['owner'], prior)['package'])
    runs._bind_module_result(run, index, child, package, predecessor)
    item['module_operation_id'] = child['id']
    require(row['staged_review_binding'] == preview_binding(run, index))
    if run.get('art_lock'):
        require(receipt is None or receipt.get('job_id') == child['job_id'], 'character_calls_changed')
        bind_calls(run, item, package, receipt)


def _inspect(runs, db, run, expected_revision, preview_id, accepted_issue_id, reason, calls):
    require(all(type(s) is str and s.strip() for s in (preview_id, accepted_issue_id, reason))
            and len(reason) <= 2000 and type(expected_revision) is int)
    project = runs.store._project(db, run['owner'], run['project_id'])
    runs.store._revision(project, expected_revision)
    index, latest, recordings = inspect(runs, db, run, project, for_selection=True)
    item = run['items'][index]
    previous = item['shot_preview']
    require(index not in selected_indices(run) and 'staged_review' in run
            and not any(previous.get(k) for k in ('revision_attempt_id', 'revision_remaining', 'structure_anchors',
                                                   'selection_receipt_sha256', 'regression'))
            and not any(t.get('module_operation_id') or t.get('module_version_id') for t in run['items'][index+1:])
            and not run['production_scope'].get('blockers') and 'draft' not in run['intents'])
    prior_run_sha256 = digest(run)
    # Verify the same original prefix that was frozen at the first directed redraw.
    entries = [r for r in run[redraw.HISTORY] if r['index'] == index]
    require(len(entries) in (1, 2))
    entry = entries[0]
    require(preview_id == entry['prior_preview_id'] and entry['issue_id'] == accepted_issue_id
            and all(e['recordings_sha256'] == digest(recordings) for e in entries))
    original_item = dict(item, shot_preview=_without(previous, 'directed_redraw_key', 'directed_redraw_sha256'))
    source = dict(run, items=run['items'][:index] + [original_item] + run['items'][index+1:],
                  directed_redraws=[r for r in run[redraw.HISTORY] if r['index'] != index])
    prefix = _prefix(runs, db, source, index + 1)
    require(digest(prefix) == entry['prefix_sha256'] and (len(entries) == 1 or
            digest(prefix[:-1]) == entries[1]['prefix_sha256']))
    original = _module_child(db, run, run['intents']['module:' + str(index)], latest['configuration_sha256'])
    first, child, row, last = _chain(db, run, index, original, runs._film_service(), previous)
    require(last['operation_sha256'] == digest(latest) and first['staged_review_binding'] == preview_binding(run, index))
    finding, plan = _accepted_finding(row, accepted_issue_id)
    manifest = row['snapshot_manifest']
    require(all(plan[k] == entry[k] for k in ('target', 'checks', 'evidence'))
            and row['review_intent']['project_id'] == run['project_id']
            and row['clip']['run_id'] == manifest['production_run_id'] == run['id']
            and row['clip']['version_id'] == row['id']
            and manifest['sha256'] == digest(_without(manifest, 'sha256'))
            and manifest['scene_id'] == item['scene_id'] and manifest['project_id'] == run['project_id']
            and manifest['project_revision'] == expected_revision and manifest['film_sha256'] == run['film_sha256']
            and manifest.get('production_timeline_sha256') == run.get('production_timeline_sha256')
            and manifest['snapshot_sha256'] == row['snapshot_sha256'] == row['clip']['source_sha256']
            and manifest['frame_window'] == first['snapshot_manifest']['frame_window']
            and [s['package_sha256'] for s in manifest['sources']] ==
                [e['package_sha256'] for e in prefix[:-1]] + [entry['prior_package_sha256']])
    state = _restore(run, index, previous, entry, first, row)
    _bind(runs, db, run, index, child, row, calls, prefix)
    require(item['module_package_sha256'] == entry['prior_package_sha256'])
    item['shot_preview'] = state
    ProductionShotPreviews._update_staged_summary(run)
    return dict(schema=SCHEMA, owner=run['owner'], project_id=run['project_id'], run_id=run['id'],
                expected_revision=expected_revision, film_sha256=run['film_sha256'], index=index, scene_id=item['scene_id'],
                preview_id=preview_id, version_id=row['version_id'], operation_id=child['id'], clip_sha256=row['clip']['sha256'],
                package_sha256=item['module_package_sha256'], module_sha256=item['module_sha256'],
                character_calls_sha256=digest(item.get('character_calls')), previous_run_sha256=prior_run_sha256,
                previous_finished_at=run['finished_at'], previous_state=previous, latest_redraw=last,
                selected_state_sha256=digest(state), accepted_issue_id=accepted_issue_id, accepted_finding=finding,
                reason=reason, quality_comparison=state['quality_comparison'])


def _prepare(runs, db, run, expected_revision, preview_id, accepted_issue_id, reason, idem, calls):
    proof = _inspect(runs, db, run, expected_revision, preview_id, accepted_issue_id, reason, calls)
    receipt = dict(proof, proof_sha256=digest(proof), request_id=idem, created_at=time.time())
    receipt['sha256'] = digest(receipt)
    run.setdefault(HISTORY, []).append(receipt)
    run['items'][proof['index']]['shot_preview']['manual_selection_sha256'] = receipt['sha256']
    run.update(status='queued', finished_at=None, error=None)
    selected_indices(run)
    _no_orphans(db, run)
    return receipt


def _reader(runs):
    path = Path(runs.store.path).resolve(strict=True)
    db = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA query_only=ON')
    db.execute('BEGIN')
    return closing(db)


def _read(runs, db, owner, run_id):
    run = runs._read(db, run_id, owner)
    require(run['id'] == run_id and run['owner'] == owner)
    return run


def preflight(runs, owner, run_id, expected_revision, preview_id, accepted_issue_id, reason):
    with _reader(runs) as db:
        run = _read(runs, db, owner, run_id)
        calls = _character_calls(runs, db, run, preview_id)
        receipt = _prepare(runs, db, run, expected_revision, preview_id, accepted_issue_id, reason, None, calls)
    return dict(eligible=True, new_recordings=0, new_scene_modules=0, new_correction_modules=0, submissions=0,
                **{k: receipt[k] for k in ('proof_sha256', 'index', 'scene_id', 'preview_id', 'version_id',
                   'operation_id', 'clip_sha256', 'accepted_issue_id', 'accepted_finding', 'reason', 'quality_comparison')})


def resume(runs, owner, run_id, expected_revision, preview_id, accepted_issue_id, reason, idem, proof_sha256):
    require(type(idem) is str and idem.strip() and len(idem) <= 128)
    with _reader(runs) as db:
        run = _read(runs, db, owner, run_id)
        replay = any(r['request_id'] == idem for r in run.get(HISTORY, []))
        calls = None if replay else _character_calls(runs, db, run, preview_id)
    with runs.store.lock, runs.store.transaction() as db:
        run = _read(runs, db, owner, run_id)
        for receipt in run.get(HISTORY, []):
            if receipt['request_id'] == idem:
                require(receipt == selection_for(run, receipt['index']) and receipt['proof_sha256'] == proof_sha256
                        and receipt['expected_revision'] == expected_revision and receipt['preview_id'] == preview_id
                        and receipt['accepted_issue_id'] == accepted_issue_id and receipt['reason'] == reason,
                        'idempotency_conflict')
                return receipt
        receipt = _prepare(runs, db, run, expected_revision, preview_id, accepted_issue_id, reason, idem, calls)
        require(receipt['proof_sha256'] == proof_sha256)
        runs._write(db, run)
        return receipt
