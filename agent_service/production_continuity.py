"""Cut-point and memory continuity checks for structured shot states."""
from copy import deepcopy
import json

from agent_service.contracts import ServiceError


SCHEMA = 'video.production-continuity-cut.v1'
MEMORY_SCHEMA = 'video.production-continuity-memory.v1'
TRANSITIONS = frozenset({'continuous', 'time_jump', 'view_change', 'memory'})
FIELDS = ('stance', 'facing', 'gaze', 'props', 'action_progress', 'camera', 'lighting')
MAX_STATE_BYTES = 8192
MAX_REASON = 1000


def require(value, code='production_continuity_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def _state(value, code):
    require(type(value) is dict and all(type(key) is str and key for key in value), code)
    try:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True,
            separators=(',', ':')).encode('utf-8')
    except (TypeError, ValueError, UnicodeError, RecursionError):
        raise ServiceError(code, 422) from None
    require(len(raw) <= MAX_STATE_BYTES, code, 413)
    return deepcopy(value)


def _reason(value):
    require(type(value) is str and len(value) <= MAX_REASON,
        'production_continuity_reason_invalid')
    return value


def _transition(value):
    require(value in TRANSITIONS, 'production_continuity_transition_invalid')
    return value


def _compare(previous, following, reason, transition, *, allow_unused_reason=False):
    if previous is None or following is None:
        return dict(schema=SCHEMA, status='pending', transition=transition,
            changed_fields=[], issues=[dict(code='missing_continuity_side')],
            reason=reason)
    changed = sorted(key for key in set(previous) | set(following)
        if previous.get(key) != following.get(key))
    if not changed:
        if reason.strip() and not allow_unused_reason:
            return dict(schema=SCHEMA, status='failed', transition=transition,
                changed_fields=[], issues=[dict(code='unused_continuity_reason')],
                reason=reason)
        return dict(schema=SCHEMA, status='passed', transition=transition,
            changed_fields=[], issues=[], reason=reason)
    if reason.strip():
        return dict(schema=SCHEMA, status='declared', transition=transition,
            changed_fields=changed, issues=[], reason=reason)
    return dict(schema=SCHEMA, status='failed', transition=transition,
        changed_fields=changed,
        issues=[dict(code='undeclared_continuity_change', field=field) for field in changed],
        reason=reason)


def check_cut(previous_state, entry_state, *, change_reason='', transition='continuous'):
    previous = None if previous_state is None else _state(
        previous_state, 'production_continuity_previous_state_invalid')
    entry = None if entry_state is None else _state(
        entry_state, 'production_continuity_entry_state_invalid')
    return _compare(previous, entry, _reason(change_reason), _transition(transition))


def check_memory(source_state, recalled_state, left_state, return_state, *, change_reason=''):
    states = [None if value is None else _state(
        value, 'production_continuity_memory_state_invalid')
        for value in (source_state, recalled_state, left_state, return_state)]
    reason = _reason(change_reason)
    recall = _compare(states[0], states[1], reason, 'memory', allow_unused_reason=True)
    returned = _compare(states[2], states[3], reason, 'memory', allow_unused_reason=True)
    statuses = {recall['status'], returned['status']}
    status = ('pending' if 'pending' in statuses else 'failed' if 'failed' in statuses
        else 'declared' if 'declared' in statuses else 'passed')
    issues = ([dict(issue, scope='recall') for issue in recall['issues']]
        + [dict(issue, scope='return') for issue in returned['issues']])
    return dict(schema=MEMORY_SCHEMA, status=status, recall=recall, return_=returned,
        issues=issues)


def check_seams(shots):
    require(type(shots) is list and len(shots) <= 48,
        'production_continuity_sequence_invalid')
    require(all(type(row) is dict and type(row.get('shot_id')) is str and row['shot_id']
        for row in shots), 'production_continuity_sequence_invalid')
    seams = []
    for previous, current in zip(shots, shots[1:]):
        report = check_cut(previous.get('exit_state'), current.get('entry_state'),
            change_reason=current.get('change_reason', ''),
            transition=current.get('transition', 'continuous'))
        seams.append(dict(report, from_shot=previous['shot_id'],
            to_shot=current['shot_id']))
    return seams
