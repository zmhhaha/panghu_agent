"""Select representative revision frames without starving blocking issues."""
from copy import deepcopy
import json
import re

from agent_service.contracts import ServiceError
from .hyperframes_film_limits import MAX_FRAMES as MAX_FILM_FRAMES


SCHEMA = 'video.production-revision-evidence-selection.v1'
GROUP_SCHEMA = 'video.production-revision-evidence-groups.v1'
GROUP_ITEM_SCHEMA = 'video.production-revision-evidence-group.v1'
_SEVERITY = {'blocker': 0, 'major': 1, 'minor': 2}
_CLIP_MEDIA = {'video/mp4', 'video/webm'}


def revision_issues(ordinary, spatial=(), beats=()):
    """Keep one ordered list for the request, evidence selection and retry history."""
    result = []
    for source, rows in (('ordinary', ordinary), ('spatial', spatial), ('beat', beats)):
        for issue in rows:
            if issue.get('beat_status', issue.get('status', 'needs_revision')) != 'needs_revision':
                continue
            row = {k: issue[k] for k in ('issue_id', 'id', 'beat_id', 'shot_id', 'severity', 'kind',
                   'start_seconds', 'end_seconds', 'problem', 'reason', 'change_target') if k in issue}
            row.update(source=source, frame_ids=list(issue.get('frame_ids', issue.get('evidence_frame_ids', ()))))
            if not row.get('problem') and issue.get('observation'):
                row['problem'] = issue['observation']
            result.append(row)
    return result


def revision_instruction(issues, frames, *, limit):
    """Compact each finding separately so a verbose first item cannot erase the rest."""
    times = {f['frame_id']: round(f['time_seconds'] * 24) for f in frames if 'time_seconds' in f}
    for size in (1200, 500, 240, 120, 60):
        notes = []
        for i, issue in enumerate(issues, 1):
            ids = [times.get(k, k) for k in issue['frame_ids']]
            label = issue.get('issue_id') or issue.get('beat_id') or issue.get('id') or i
            notes.append(dict(source=issue['source'], id=label, severity=issue.get('severity', 'required'),
                frames=ids, problem=(issue.get('problem') or issue.get('reason') or '')[:size],
                change_target=issue.get('change_target', '')[:size]))
        encoded = json.dumps(notes, ensure_ascii=False, separators=(',', ':'))
        if len(encoded) <= limit:
            return encoded
    raise ServiceError('production_revision_instruction_too_large', 413)


_MARKER = re.compile(r'(异常帧|对照帧)\s*[:：]?\s*[\[［【]([^\]］】\[［【]*)[\]］】]')


def _frame_roles(row, ids):
    """Return labelled references, or None when the report has no role labels."""
    problem = row.get('problem') or ''
    if row.get('source', 'ordinary') != 'ordinary' or not re.search(r'(?:异常帧|对照帧)\s*[:：\[［【]', problem):
        return None
    groups = {'异常帧': [], '对照帧': []}
    for role, body in _MARKER.findall(problem):
        for key in re.split(r'[,，、\s]+', body):
            if key in ids and key not in groups[role]:
                groups[role].append(key)
    # A comparison (or an ambiguous label) cannot establish symptom coverage.
    ambiguous = set(groups['异常帧']).intersection(groups['对照帧'])
    return ([k for k in groups['异常帧'] if k not in ambiguous],
            [k for k in groups['对照帧'] if k not in ambiguous])


def recheck_symptom(finding, frames, problem):
    """Recheck the primary symptom on the clip clock, never a previous round's IDs."""
    ids = [key for key in finding.get('frame_ids', ()) if key in frames]
    roles = _frame_roles(finding, ids)
    if roles is None:
        return None, problem
    if not roles[0]:
        return False, problem
    prose = _MARKER.sub('', problem)
    prose = re.sub(r'frame-[0-9]+',
                   lambda match: f"{frames[match[0]] / 24:.6f}秒" if match[0] in ids else '此前样本',
                   prose)
    return frames[roles[0][0]], prose.strip()


def revision_selection(issues, frames, *, context_frames=(), prefer_symptoms=False, advisory=()):
    """Prioritize representative poses, then add real neighboring observations."""
    if not frames and not prefer_symptoms:
        return select_revision_frames(issues)
    times = {f['frame_id']: round(f['time_seconds'] * 24) for f in frames}
    # A non-mandatory finding may help choose a mandatory check's image.
    # It never adds references or becomes a new revision target.
    hints = {}
    if prefer_symptoms:
        for hint in advisory:
            roles = _frame_roles(hint, [k for k in hint.get('frame_ids', ()) if k in times])
            if roles:
                for key in roles[0]:
                    hints.setdefault(key, len(hints))
    ordered, controls = [], {}
    for i, row in enumerate(issues):
        ids = sorted((k for k in row['frame_ids'] if k in times), key=times.get)
        roles = _frame_roles(row, ids) if prefer_symptoms else None
        if roles is None:
            middle = (len(ids) - 1) // 2
            ids = ids[middle:middle+1] + ids[:middle] + ids[middle+1:]
            if hints and row.get('source') in ('beat', 'spatial') and row.get('severity') != 'minor':
                ids.sort(key=lambda key: hints.get(key, len(hints)))
        else:
            ids, contrast = roles
            # Only these symptom IDs may establish coverage for this issue.
            controls[i] = contrast if ids else []
        ordered.append(dict(row, frame_ids=ids))
    # A minor clothing or contact fault still needs a representative image
    # before a long beat gets a second one.
    ranked = sorted(range(len(ordered)), key=lambda i: _SEVERITY.get(ordered[i].get('severity'), 1))
    if controls:
        # A broad beat or spatial finding can share an ordinary issue's
        # symptom frame. Spend the slot once if both cite the same picture.
        symptoms = [ordered[i]['frame_ids'][0] for i in ranked if i in controls and ordered[i]['frame_ids']]
        for i in ranked:
            if i not in controls:
                ordered[i]['frame_ids'].sort(key=lambda key: key not in symptoms)
    selected = []
    for i in ranked:
        ids = ordered[i]['frame_ids']
        if ids and not set(ids).intersection(selected) and len(selected) < 4:
            selected.append(ids[0])
    anchors = list(selected)
    by_time = {n: k for k, n in times.items()}
    if prefer_symptoms:
        if not selected:
            return _selection_result(ordered, selected, times, block_missing=True)
        # Pair findings with normal samples and remaining verified symptoms
        # before filling spare slots from unrelated gestures.
        for i in ranked:
            if controls.get(i) and not set(controls[i]).intersection(selected) and len(selected) < 4:
                selected.append(controls[i][0])
        for i in ranked:
            if i in controls:
                for key in ordered[i]['frame_ids'] + controls[i]:
                    if key not in selected and len(selected) < 4:
                        selected.append(key)
    # Show the author a second gesture before filling spare slots with neighbors.
    # No cited issue loses its representative, and no new frame is synthesized.
    for n in context_frames:
        if n in by_time and by_time[n] not in selected and len(selected) < 4:
            selected.append(by_time[n])
    for delta in (-1, 1):
        for anchor in anchors:
            adjacent = by_time.get(times[anchor] + delta)
            if adjacent and adjacent not in selected and len(selected) < 4:
                selected.append(adjacent)
    for anchor in select_revision_frames(ordered)['frame_ids']:
        if anchor not in selected and len(selected) < 4:
            selected.append(anchor)
    if context_frames:
        # The ordinary selector may repeat an already selected representative.
        for i in ranked:
            for frame in ordered[i]['frame_ids']:
                if frame not in selected and len(selected) < 4:
                    selected.append(frame)
    return _selection_result(ordered, selected, times, block_missing=prefer_symptoms)


def _selection_result(ordered, selected, times, *, block_missing):
    result = dict(schema=SCHEMA, max_frames=4)
    result['frame_ids'] = sorted(selected, key=times.get)
    result['covered_issue_indices'] = [i for i, row in enumerate(ordered) if set(row['frame_ids']).intersection(selected)]
    result['insufficient_evidence_issue_indices'] = [i for i, row in enumerate(ordered) if not row['frame_ids']]
    missed = [i for i, row in enumerate(ordered) if row['frame_ids'] and i not in result['covered_issue_indices']]
    result['unassessed_issue_indices'] = missed
    blocked = sorted(missed + result['insufficient_evidence_issue_indices']) if block_missing else missed
    result['blocking_unassessed_issue_indices'] = [i for i in blocked if ordered[i].get('severity') != 'minor']
    return result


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
        and 0 <= start < end <= MAX_FILM_FRAMES, 'production_revision_clip_invalid')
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
