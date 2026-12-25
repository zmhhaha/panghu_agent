"""Read-only creative evidence alongside, never inside, sampling or selection."""
from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import sqlite3

from agent_service.contracts import ServiceError, digest


def cut_coverage(row):
    """Describe detection candidates and exact frame gaps on the existing clip clock.

    A plan is not an observed cut; neither a transition detector nor a motion peak
    establishes one. Absence from either detector is not evidence of no cut.
    Requested frames are kept separate from actually returned review frames.
    """
    manifest = row.get('snapshot_manifest') or {}
    window = manifest.get('frame_window') or {}
    if not all(key in window for key in ('start_frame', 'end_frame')):
        return dict(status='unavailable', reason='missing_frame_window', candidates=[], supplement_batches=[])
    start, end = window['start_frame'], window['end_frame']
    count = end - start
    candidates = {}

    def add(n, source, evidence):
        if type(n) is int and 0 <= n < count:
            candidate = candidates.setdefault(n, dict(frame=n, absolute_frame=start+n,
                classification='unconfirmed_candidate', sources=[], support=[]))
            candidate['sources'].append(source)
            candidate['support'].append(evidence)

    origin = manifest.get('shot_start_frame', start)
    length = manifest.get('shot_end_frame', end) - origin
    for at in row.get('directed_cuts', ()):
        add(origin - start + round(at * length), 'director_plan', dict(at_fraction=at))
    diagnostics = row.get('diagnostics') or {}
    for seconds in diagnostics.get('transitions', ()):
        add(round(seconds * 24), 'transition_detector', dict(clip_seconds=seconds))
    for n in diagnostics.get('motion_peak_frames', ()):
        add(n, 'motion_peak', dict(clip_frame=n))
    requested = set((row.get('review_sampling') or {}).get('frame_indices', ()))
    report = (row.get('review_progress') or {}).get('clip') or {}
    observed = {round(f['time_seconds'] * 24): f['frame_id']
                for f in report.get('frames', ()) if 'time_seconds' in f and 'frame_id' in f}
    batches = []
    for n, candidate in sorted(candidates.items()):
        pair = [f for f in (n-1, n) if 0 <= f < count]
        context = [f for f in (n-2, n-1, n, n+1) if 0 <= f < count]
        missing = [f for f in context if f not in observed]
        candidate.update(pair_frames=pair, context_frames=context,
            boundary_limited=n == 0, requested_frames=[f for f in context if f in requested],
            observed_frames=[dict(frame=f, frame_id=observed[f]) for f in context if f in observed],
            missing_frames=missing, pair_covered=n > 0 and all(f in observed for f in pair),
            before_frame=n-1 if n else None, after_frame=n)
        if missing and n > 0:
            # Always supply both sides together, even when one already exists.
            batches.append(dict(candidate_frame=n, frame_indices=context,
                missing_frames=missing, clock='clip-local-24fps',
                absolute_frame_indices=[start+f for f in context],
                source_preview_id=row.get('id'), source_sha256=(row.get('clip') or {}).get('sha256'),
                action='extract_and_review_same_source', submitted=False))
    return dict(status='available', fps=24, clip_start_frame=start, frame_count=count,
        detection_status=diagnostics.get('status', 'unavailable'),
        inspected_limit_seconds=diagnostics.get('inspected_limit_seconds'),
        interpretation='计划与检测均非切点确认；未命中不能证明没有切换，运动峰也可能是连续动作。',
        candidates=[candidates[n] for n in sorted(candidates)], supplement_batches=batches)


def _preview(row):
    report = (row.get('review_progress') or {}).get('clip') or {}
    return dict(preview_id=row['id'], version_id=row['version_id'], baseline_id=row.get('baseline_id'),
        status=row['status'], clip=deepcopy(row.get('clip')), snapshot_sha256=digest(row.get('snapshot_manifest')),
        sampling=deepcopy(row.get('review_sampling')), cut_coverage=cut_coverage(row),
        **({'revision_diff': deepcopy(row['revision_diff'])} if 'revision_diff' in row else {}),
        review=dict(source=deepcopy(report.get('source')), frames=deepcopy(report.get('frames', [])),
            issues=deepcopy(report.get('issues', [])), visual_checks=deepcopy(report.get('visual_checks', [])),
            aesthetics=deepcopy(report.get('aesthetics')), summary=report.get('summary')),
        comparison=deepcopy((row.get('review_progress') or {}).get('comparison')))


def query_evidence(path, owner, run_id):
    """Join already retained records. SQLite enforces no writes, even accidentally."""
    uri = Path(path).resolve(strict=True).as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True, timeout=15)) as db:
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        raw = db.execute('SELECT document FROM production_runs WHERE id=? AND owner=?', (run_id, owner)).fetchone()
        if raw is None:
            raise ServiceError('production_run_not_found', 404)
        run = json.loads(raw[0])
        previews = [json.loads(r[0]) for r in db.execute(
            'SELECT document FROM production_shot_previews WHERE run_id=? AND owner=?', (run_id, owner))]
        previews.sort(key=lambda r: (r.get('created_at', 0), r['id']))
        scenes = []
        for index, item in enumerate(run['items']):
            state = item.get('shot_preview') or {}
            rows = [r for r in previews if r['index'] == index]
            versions = list(dict.fromkeys([r['version_id'] for r in rows] +
                [v for v in (state.get('original_version_id'), item.get('module_version_id'),
                             state.get('selected_version_id')) if v]))
            artifacts = []
            for version_id in versions:
                saved = db.execute('SELECT v.operation_id,v.package,o.document FROM film_module_versions v '
                    'JOIN film_module_operations o ON o.id=v.operation_id '
                    'WHERE v.id=? AND v.owner=? AND v.project_id=? AND o.owner=?',
                    (version_id, owner, run['project_id'], owner)).fetchone()
                if saved is None:
                    artifacts.append(dict(version_id=version_id, status='unavailable'))
                    continue
                operation_id, package, operation = saved
                package, operation = json.loads(package), json.loads(operation)
                artifacts.append(dict(version_id=version_id, operation_id=operation_id, status='retained',
                    package_sha256=digest(package), input_sha256=package.get('input_sha256'),
                    result_sha256=package.get('result_sha256'),
                    module_sha256=digest((package.get('result') or {}).get('module')),
                    strategy=deepcopy((package.get('result') or {}).get('strategy')),
                    instruction=(package.get('input_document') or {}).get('scene', {}).get('instruction'),
                    request_instruction=operation.get('request', {}).get('instruction'),
                    revision_evidence=deepcopy(operation.get('revision_evidence'))))
            scenes.append(dict(index=index, scene_id=item['scene_id'],
                first_retained_preview_id=rows[0]['id'] if rows else None,
                first_retained_preview_version_id=rows[0]['version_id'] if rows else None,
                author_first_write_available=False,
                delivered_version_id=item.get('module_version_id'),
                selected_version_id=state.get('selected_version_id'), selection_status=state.get('status'),
                selection_basis=deepcopy({key: state[key] for key in (
                    'quality_comparison', 'regression', 'spatial_review', 'staged_review',
                    'revision_issues', 'revision_evidence', 'revision_history', 'error') if key in state}),
                artifacts=artifacts, previews=[_preview(r) for r in rows]))
        return dict(schema='video.production-creative-evidence.v1', run_id=run_id,
            project_id=run['project_id'], read_only=True, scenes=scenes)
