"""Select representative revision frames without starving blocking issues."""
from copy import deepcopy

from agent_service.contracts import ServiceError


SCHEMA = 'video.production-revision-evidence-selection.v1'
GROUP_SCHEMA = 'video.production-revision-evidence-groups.v1'
GROUP_ITEM_SCHEMA = 'video.production-revision-evidence-group.v1'
_SEVERITY = {'blocker': 0, 'major': 1, 'minor': 2}
_CLIP_MEDIA = {'video/mp4', 'video/webm'}


def require(value, code='production_revision_evidence_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def _rows(issues):
    rows = []
    for index, issue in enumerate(issues):
        if not isinstance(issue, dict):
            continue
        if issue.get('status', 'needs_revision') != 'needs_revision':
            continue
        severity = issue.get('severity')
        if severity not in _SEVERITY:
            severity = 'major'
        frames = list(dict.fromkeys(row for row in issue.get('frame_ids', ())
            if type(row) is str and row))
        rows.append(dict(index=index, severity=severity, frame_ids=frames))
    return rows


def select_revision_frames(issues, *, max_frames=4):
    require(type(issues) is list and type(max_frames) is int and 1 <= max_frames <= 4)
    rows = _rows(issues)
    selected, used, covered, insufficient = [], set(), set(), []
    blocking = sorted((row for row in rows if row['severity'] != 'minor'),
        key=lambda row: (_SEVERITY[row['severity']], row['index']))
    for row in blocking:
        if not row['frame_ids']:
            insufficient.append(row['index'])
            continue
        if any(frame in used for frame in row['frame_ids']):
            covered.add(row['index'])
            continue
        if len(selected) >= max_frames:
            continue
        frame = row['frame_ids'][0]
        selected.append(frame)
        used.add(frame)
        covered.add(row['index'])
    fill_order = sorted(rows, key=lambda row: (_SEVERITY[row['severity']], row['index']))
    for row in fill_order:
        if len(selected) >= max_frames:
            break
        for frame in row['frame_ids']:
            if frame not in used:
                selected.append(frame)
                used.add(frame)
                covered.add(row['index'])
                break
    for row in blocking:
        if row['index'] not in covered and row['index'] not in insufficient:
            if any(frame in used for frame in row['frame_ids']):
                covered.add(row['index'])
    unassessed = [row['index'] for row in rows
        if row['index'] not in covered and row['index'] not in insufficient]
    blocking_unassessed = [row['index'] for row in blocking
        if row['index'] not in covered and row['index'] not in insufficient]
    return dict(schema=SCHEMA, max_frames=max_frames, frame_ids=selected,
        covered_issue_indices=sorted(covered),
        unassessed_issue_indices=unassessed,
        blocking_unassessed_issue_indices=blocking_unassessed,
        insufficient_evidence_issue_indices=insufficient)


def _checksum(value):
    require(type(value) is str and len(value) == 64
        and all(char in '0123456789abcdef' for char in value),
        'production_revision_clip_invalid')
    return value


def _clip(clip, active):
    require(type(clip) is dict and set(clip) == {'clip_id', 'start_frame',
        'end_frame', 'sha256', 'mime_type', 'bytes', 'issue_indices'},
        'production_revision_clip_invalid')
    require(type(clip['clip_id']) is str and 0 < len(clip['clip_id']) <= 200,
        'production_revision_clip_invalid')
    start, end = clip['start_frame'], clip['end_frame']
    require(type(start) is int and type(end) is int
        and 0 <= start < end <= 7200, 'production_revision_clip_invalid')
    _checksum(clip['sha256'])
    require(clip['mime_type'] in _CLIP_MEDIA, 'production_revision_clip_invalid')
    require(type(clip['bytes']) is int
        and 0 < clip['bytes'] <= 256 * 1024 * 1024,
        'production_revision_clip_invalid')
    indices = clip['issue_indices']
    require(type(indices) is list and 1 <= len(indices) <= 32
        and all(type(index) is int for index in indices)
        and len(set(indices)) == len(indices)
        and all(index in active for index in indices),
        'production_revision_clip_invalid')
    return deepcopy(clip)


def _clips(value, active):
    require(type(value) is list and len(value) <= 16,
        'production_revision_clips_invalid')
    seen, result = set(), []
    for clip in value:
        checked = _clip(clip, active)
        require(checked['clip_id'] not in seen,
            'production_revision_clip_duplicate')
        seen.add(checked['clip_id'])
        result.append(checked)
    return result


def group_revision_frames(issues, *, max_frames=4, max_groups=8, clips=None):
    require(type(issues) is list and type(max_frames) is int
        and 1 <= max_frames <= 4 and type(max_groups) is int
        and 1 <= max_groups <= 16, 'production_revision_groups_invalid')
    rows = _rows(issues)
    active = {row['index'] for row in rows}
    blocking = {row['index'] for row in rows if row['severity'] != 'minor'}
    insufficient = {row['index'] for row in rows if not row['frame_ids']}
    remaining = active - insufficient
    checked_clips = _clips(clips or [], active)
    groups, assigned = [], set()
    for round_number in range(1, max_groups + 1):
        if not remaining:
            break
        subset = sorted(remaining)
        selection = select_revision_frames(
            [issues[index] for index in subset], max_frames=max_frames)
        covered = {subset[local] for local in selection['covered_issue_indices']}
        if not covered:
            break
        group = dict(schema=GROUP_ITEM_SCHEMA, round=round_number,
            frame_ids=selection['frame_ids'],
            covered_issue_indices=sorted(covered),
            unassessed_issue_indices=sorted(
                subset[local] for local in selection['unassessed_issue_indices']),
            blocking_unassessed_issue_indices=sorted(
                subset[local] for local in
                selection['blocking_unassessed_issue_indices']),
            insufficient_evidence_issue_indices=sorted(
                subset[local] for local in
                selection['insufficient_evidence_issue_indices']),
            clip_ids=[])
        for clip in checked_clips:
            if clip['clip_id'] in assigned:
                continue
            if set(clip['issue_indices']) & covered:
                group['clip_ids'].append(clip['clip_id'])
                assigned.add(clip['clip_id'])
        groups.append(group)
        remaining -= covered
    covered_all = {index for group in groups
        for index in group['covered_issue_indices']}
    unresolved = sorted(remaining & blocking)
    return dict(schema=GROUP_SCHEMA, max_frames=max_frames,
        max_groups=max_groups, groups=groups, clips=checked_clips,
        unassigned_clip_ids=sorted(clip['clip_id'] for clip in checked_clips
            if clip['clip_id'] not in assigned),
        covered_issue_indices=sorted(covered_all),
        unassessed_issue_indices=sorted(active - covered_all),
        blocking_unassessed_issue_indices=sorted(blocking - covered_all),
        insufficient_evidence_issue_indices=sorted(insufficient),
        unresolved_blocking_issue_indices=unresolved,
        exhausted=bool(unresolved))
