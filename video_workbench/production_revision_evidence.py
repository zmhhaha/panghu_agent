"""Select representative revision frames without starving blocking issues."""
from agent_service.contracts import ServiceError


SCHEMA = 'video.production-revision-evidence-selection.v1'
_SEVERITY = {'blocker': 0, 'major': 1, 'minor': 2}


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
