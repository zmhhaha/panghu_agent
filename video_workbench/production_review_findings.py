"""Attach authenticated sampled evidence and exact repair scopes to findings."""

from copy import deepcopy

from agent_service.contracts import digest
from .production_review_geometry import subtitle_check_for_issue


CHECKS = {'subtitle_clipping': '字幕裁切', 'subtitle_safe_area': '画面安全区'}


def _scope(start, end, duration, fps):
    if start == end:
        if start < duration:
            end = min(duration, start + 1 / fps)
        else:
            start = max(0, end - 1 / fps)
    return dict(kind='time_range', start_seconds=start, end_seconds=end)


def bind_findings(issues, context, document, operation_id):
    frames = {row['frame_id']: row for row in document['observation']['frames']}
    duration = context['film']['total_seconds']
    fps = context.get('review_viewport', {}).get('fps', 24)
    source = context['source']
    bound = []
    reported_checks = set()
    for issue in issues:
        row = deepcopy(issue)
        check = subtitle_check_for_issue(issue)
        if check:
            row.update(check=check, title=CHECKS[check])
            reported_checks.add(check)
        row['id'] = 'finding-' + digest(dict(source=source, issue=issue))[:24]
        row['evidence'] = dict(source=deepcopy(source), measurement_status='sampled',
            frames=[_frame_evidence(frames[frame_id], operation_id) for frame_id in row['frame_ids']])
        row['requirement_item'] = dict(
            scope=_scope(row['start_seconds'], row['end_seconds'], duration, fps),
            problem=row['problem'], expected=row['change_target'])
        bound.append(row)
    checks = [dict(check=check, status='findings' if check in reported_checks else 'unavailable',
                   reason=None if check in reported_checks else 'sample_geometry_unavailable',
                   scope='sampled_frames', observed_frames=len(frames)) for check in CHECKS]
    return bound, checks


def selected_impact(items, scenes):
    touched = [index for index, scene in enumerate(scenes) if any(
        item['scope']['start_seconds'] < scene['end_seconds']
        and item['scope']['end_seconds'] > scene['start_seconds'] for item in items)]
    direct = set(touched)
    return dict(direct_scene_ids=[scenes[index]['scene_id'] for index in touched],
        continuity_scene_ids=[scenes[index]['scene_id'] for index in range(touched[0], len(scenes))
                              if index not in direct]) if touched else dict(direct_scene_ids=[], continuity_scene_ids=[])


def verification_scope(scenes, impact):
    direct = set(impact['direct_scene_ids'])
    continuity = set(impact['continuity_scene_ids'])
    first = next(index for index, scene in enumerate(scenes) if scene['scene_id'] in direct)
    return [
        dict(scene_id=scene['scene_id'], start_seconds=scene['start_seconds'], end_seconds=scene['end_seconds'],
             role='direct' if scene['scene_id'] in direct else 'continuity' if scene['scene_id'] in continuity
             else 'adjacent')
        for scene in scenes[max(0, first - 1):]
    ]


def _frame_evidence(frame, operation_id):
    return dict(frame_id=frame['frame_id'], time_seconds=frame['time_seconds'],
                sha256=frame['sha256'],
                image_url=f'/api/v1/refinements/{operation_id}/frames/{frame["frame_id"]}')


def verification_coverage(document, scope, source, operation_id):
    frames = document['observation']['frames']
    scenes = []
    for index, scene in enumerate(scope):
        sample = [_frame_evidence(frame, operation_id) for frame in frames
                  if scene['start_seconds'] <= frame['time_seconds'] < scene['end_seconds']
                  or index == len(scope) - 1 and frame['time_seconds'] == scene['end_seconds']]
        scenes.append(dict(scene, frames=sample))
    transitions = [
        dict(from_scene_id=previous['scene_id'], to_scene_id=following['scene_id'],
             time_seconds=following['start_seconds'],
             before_frame_id=previous['frames'][-1]['frame_id'] if previous['frames'] else None,
             after_frame_id=following['frames'][0]['frame_id'] if following['frames'] else None)
        for previous, following in zip(scenes, scenes[1:])
    ]
    return dict(scope='sampled_frames', source=deepcopy(source), scenes=scenes, transitions=transitions)


VERDICTS = {'resolved': 'resolved_in_sample', 'persists': 'still_visible', 'uncertain': 'inconclusive'}


def verification_results(original, reported, document, source, operation_id, tolerance=1 / 24):
    frames = {frame['frame_id']: frame for frame in document['observation']['frames']}
    reports = {row['issue_id']: row for row in reported}
    result = []
    for issue in original:
        candidates = [(status, reports[prefix + '-' + issue['id']])
                      for prefix, status in VERDICTS.items() if prefix + '-' + issue['id'] in reports]
        entry = dict(issue_id=issue['id'], status='inconclusive',
                     reason='post_render_finding_not_confirmed', source=deepcopy(source))
        if len(candidates) == 1:
            status, after = candidates[0]
            expected = [frame['time_seconds'] for frame in issue['evidence']['frames']]
            references = [frames[identity] for identity in after['frame_ids']]
            matching = [frame for frame in references
                        if any(abs(frame['time_seconds'] - time) <= tolerance for time in expected)]
            if matching and (status != 'resolved_in_sample' or all(
                    any(abs(frame['time_seconds'] - time) <= tolerance for frame in matching)
                    for time in expected)):
                entry.update(status=status, reason=None, detail=after['problem'],
                             frames=[_frame_evidence(frame, operation_id) for frame in matching])
        result.append(entry)
    return result
