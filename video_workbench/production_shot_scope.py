"""Durable authorization scope for trial and batched formal shot production.

The scope is part of the production journal, not a new workflow stage. It only
decides which shots may be authored or rendered; content and media identity
remain bound by the existing production run and film contracts.
"""
from copy import deepcopy
from uuid import uuid4

from agent_service.contracts import ServiceError, digest


SCHEMA = 'video.production-shot-scope.v1'
MODES = frozenset({'trial', 'batch', 'chapter', 'automatic'})
ACTIONS = frozenset({'continue', 'adopt', 'adopt_and_continue', 'pause', 'resume',
    'change_style', 'replan_visuals', 'retry_preview'})
MAX_DECISIONS = 128


def require(value, code='production_shot_scope_invalid', status=422):
    if not value:
        raise ServiceError(code, status)


def _count(value, maximum, name):
    require(type(value) is int and 1 <= value <= maximum, 'production_shot_scope_' + name + '_invalid')
    return value


def validate_request(value, scene_count):
    """Validate an explicit scope request before any paid admission."""
    if value is None:
        return None
    require(type(value) is dict and set(value) <= {'mode', 'count', 'through_index'}
        and type(value.get('mode')) is str and value['mode'] in MODES,
        'production_shot_scope_request_invalid')
    mode = value['mode']
    if mode == 'batch':
        require(('count' in value) != ('through_index' in value),
            'production_shot_scope_batch_range_required')
    else:
        require(set(value) == {'mode'}, 'production_shot_scope_range_unexpected')
    if 'count' in value:
        _count(value['count'], scene_count, 'count')
    if 'through_index' in value:
        _count(value['through_index'], scene_count, 'through')
    return deepcopy(value)


def _initial_indices(request, scene_count, mode):
    if mode == 'trial':
        return [0]
    if mode == 'batch':
        if 'count' in request:
            return list(range(request['count']))
        return list(range(request['through_index']))
    return list(range(scene_count))


def initial(value, scene_count, *, default_mode='chapter'):
    """Create a scope. Legacy projects explicitly default to the whole chapter."""
    require(type(scene_count) is int and 1 <= scene_count <= 24, 'production_shot_scope_scene_count_invalid')
    require(default_mode in {'trial', 'chapter', 'automatic'},
        'production_shot_scope_default_invalid')
    request = validate_request(value, scene_count)
    mode = request['mode'] if request is not None else default_mode
    indices = _initial_indices(request or {}, scene_count, mode)
    require(indices and len(set(indices)) == len(indices), 'production_shot_scope_request_invalid')
    return dict(schema=SCHEMA, mode=mode, requires_selection=mode in {'trial', 'batch'},
        authorized_indices=indices,
        batches=[dict(id=uuid4().hex, indices=list(indices), state='serving',
                      opened_at=0)],
        awaiting_decision=False, paused=False, pause_reason=None,
        decisions=[], adopted={}, blockers=[])


def complete(scope, scene_count):
    return len(scope['authorized_indices']) == scene_count and set(scope['authorized_indices']) == set(
        range(scene_count))


def scope_sha256(scope):
    value = {key: deepcopy(item) for key, item in scope.items() if key != 'sha256'}
    return digest(value)


def public(scope):
    value = deepcopy(scope)
    value.pop('sha256', None)
    value['sha256'] = scope_sha256(value)
    return value


def _authorize_indices(scope, scene_count, *, count=None, through_index=None, all_indices=False):
    existing = set(scope['authorized_indices'])
    remaining = [index for index in range(scene_count) if index not in existing]
    given = [name for name, value in (('count', count), ('through_index', through_index),
        ('all', None if not all_indices else True)) if value is not None]
    require(len(given) == 1, 'production_shot_scope_continuation_range_required')
    if all_indices:
        result = remaining
    elif count is not None:
        _count(count, scene_count, 'count')
        require(count <= len(remaining), 'production_shot_scope_count_exceeds_remaining')
        result = remaining[:count]
    else:
        _count(through_index, scene_count, 'through')
        result = [index for index in remaining if index < through_index]
    require(result, 'production_shot_scope_no_remaining_segments')
    return sorted(result)


def expand(scope, scene_count, *, count=None, through_index=None, all_indices=False, now):
    """Authorize one new contiguous batch without reopening prior batches."""
    scope = deepcopy(scope)
    indices = _authorize_indices(scope, scene_count, count=count, through_index=through_index,
        all_indices=all_indices)
    for batch in scope['batches']:
        if batch['state'] == 'awaiting_decision':
            batch['state'] = 'continued'
            batch['continued_at'] = now
    scope['authorized_indices'] = sorted(set(scope['authorized_indices']) | set(indices))
    scope['batches'].append(dict(id=uuid4().hex, indices=indices, state='serving', opened_at=now))
    scope['awaiting_decision'] = False
    scope['blockers'] = []
    if complete(scope, scene_count):
        scope['mode'] = 'chapter'
    return scope, indices


def awaiting(scope, blockers, *, now):
    scope = deepcopy(scope)
    scope['awaiting_decision'] = True
    scope['blockers'] = deepcopy(blockers)
    for batch in reversed(scope['batches']):
        if batch['state'] == 'serving':
            batch['state'] = 'awaiting_decision'
            batch['served_at'] = now
            break
    return scope


def adopt(scope, adopted, *, now):
    scope = deepcopy(scope)
    scope['adopted'] = dict(scope.get('adopted') or {})
    for row in adopted:
        scope['adopted'][row['scene_id']] = dict(
            module_version_id=row['module_version_id'],
            module_sha256=row['module_sha256'],
            module_package_sha256=row['module_package_sha256'],
            adopted_at=now)
    return scope


def append_decision(scope, decision):
    scope = deepcopy(scope)
    decisions = list(scope.get('decisions') or [])
    require(len(decisions) < MAX_DECISIONS, 'production_shot_scope_decision_limit', 409)
    decisions.append(deepcopy(decision))
    scope['decisions'] = decisions
    return scope
