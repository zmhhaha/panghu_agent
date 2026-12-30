"""One speculative author while the preceding scene is in the preview service.

The module operation is durable, but not part of items/intents until the serial
scheduler reaches its normal admission point with the exact same inputs.
"""
from __future__ import annotations

import os
from copy import deepcopy
from uuid import uuid4

from agent_service.contracts import ServiceError, digest

_ACTIVE = {'queued', 'submitting', 'running', 'cancelling'}
_SLOT = 'shot_lookahead'


def enabled(run):
    return (os.environ.get('VIDEO_WORKBENCH_SHOT_LOOKAHEAD') == '1'
            and run.get('renderer_mode') == 'hyperframes-film'
            and bool(run.get('shot_preview_indices')) and len(run['items']) > 1
            and not any(run.get(key) for key in (
                'layer_team_budget', 'layer_manifests', 'creative_inheritance', 'character_upgrade',
                'reuse_staged_final_cut_from_run_id', 'module_retries', 'cancelled_preview_retries',
                'source_runtime_admission_receipt', 'module_reuse', 'draft_render_id',
                'blocked_reason', 'cancel_requested', 'draining', 'workflow_checkpoint')))


def _images(run, index):
    """Only approved placements near the cut. Never infer permission from names."""
    ids = [row['scene_id'] for row in run['items'][index-1:index+1]]
    scenes = run['film']['scenes']
    left = scenes[index-1]
    end = round(left['end_seconds'] * 24) - round(left['start_seconds'] * 24)
    outgoing, incoming = set(), set()
    for item in run['image_manifest']['images']:
        candidate = item['candidate']
        identity = candidate['png']['sha256']
        for p in candidate['placements']:
            if p['scene_id'] == ids[0] and p['start_frame'] + p['frame_count'] >= end - 1:
                outgoing.add(identity)
            if p['scene_id'] == ids[1] and p['start_frame'] <= 1:
                incoming.add(identity)
    return outgoing, incoming


def handoffs(run):
    if not (run.get('image_manifest') and run.get('adopted_image_manifest_sha256')
            and run.get('film') and run.get('items')):
        return []
    result = []
    for index in range(1, len(run['items'])):
        left, right = _images(run, index)
        if not left:
            continue
        count = len(left & right)
        item = run['items'][index]
        if count == len(left):
            status, detail = 'shared', '前后场已分配同一批原图，仍需核对位置与裁切。'
        elif item.get('incoming_transition'):
            status, detail = 'transition', '已配置转场，请核对前场原图是否保持到遮挡结束。'
        else:
            status = 'check'
            detail = f'前场末尾有 {len(left)-count} 张图未分配给本场开头。若物件连续出现，请核对原图与转场。'
        result.append(dict(index=index, status=status, detail=detail,
                           image_count=len(left), shared_count=count))
    return result


def public(run):
    row = run.get(_SLOT)
    candidate = None if not row else {k: row.get(k) for k in
        ('index', 'status', 'predecessor_version_id', 'error')}
    return dict(enabled=enabled(run), candidate=candidate, handoffs=handoffs(run))


def pending(run):
    return bool(run.get(_SLOT) and run[_SLOT]['status'] not in ('discarded', 'failed', 'ready'))


def discard(store, run):
    """Drain an unbound child without calling _sync or touching the formal item."""
    row = run.get(_SLOT)
    if not row or row['status'] == 'discarded':
        return False
    row['status'] = 'discarding'
    service = store._film_service()
    try:
        child = service.module_by_request_key(run['owner'], row['intent']['key'])
    except ServiceError as exc:
        if exc.status != 404:
            raise
        child = None
    if child is not None:
        if (child['project_id'] != run['project_id'] or child['scene_id'] != run['items'][row['index']]['scene_id']
                or child['request_sha256'] != row['intent']['request_sha256']):
            raise ServiceError('production_run_child_identity_mismatch', 409)
        if child['status'] in _ACTIVE:
            if child['status'] != 'cancelling':
                service.cancel_module(run['owner'], child['id'])
            return True
        if not child.get('stop_proven'):
            return True
    row['status'] = 'discarded'
    return False


def _permitted(run, index):
    scope = run.get('production_scope') or {}
    authorized = scope.get('authorized_indices', range(len(run['items'])))
    return (enabled(run) and not scope.get('paused') and not scope.get('awaiting_decision')
            and index > 0 and index in authorized and index - 1 in authorized
            and index - 1 in run['shot_preview_indices'])


def withdraw_if_needed(store, run):
    """Run before pause/checkpoint short circuits, including after a restart."""
    row = run.get(_SLOT)
    if row and (row['status'] == 'discarding' or not _permitted(run, row['index'])):
        if discard(store, run):
            return True
        del run[_SLOT]
    return False


def _eligible(run, index):
    if (not _permitted(run, index)
            or 'module:' + str(index) in run['intents']
            or any(x.get('module_version_id') or x.get('module_operation_id') for x in run['items'][index:])):
        return False
    prev = run['items'][index-1]
    preview = prev.get('shot_preview') or {}
    return (prev.get('module_status') == 'completed' and prev.get('module_version_id')
            and not prev.get('cut_placement') and not prev.get('team_result')
            and preview.get('status') == 'reviewing' and preview.get('preview_id')
            and not preview.get('selected_version_id') and not preview.get('correction_revision')
            and not preview.get('revision_attempt_id') and not preview.get('revision_issues')
            and not preview.get('directed_redraw_sha256') and not preview.get('error'))


def advance(store, run, revision):
    """Called only from an admitted film tick, after the preview intent exists."""
    row = run.get(_SLOT)
    if not row and not enabled(run):
        return
    index = next((n for n, x in enumerate(run['items']) if not x.get('module_version_id')), None)
    if row and row['status'] == 'discarding':
        discard(store, run)
        return
    if index is None or not _eligible(run, index):
        if row:
            discard(store, run)
        return
    predecessor = run['items'][index-1]['module_version_id']
    if row:
        if row['index'] != index or row['predecessor_version_id'] != predecessor:
            discard(store, run)
            return
        if row['status'] in ('ready', 'failed', 'discarded'):
            return
    else:
        # Local preparation may be unavailable (e.g. a deferred layer manifest).
        # Allow serial admission to handle it after this review.
        try:
            store._require_film_configuration(run)
            request = store._film_child_request(deepcopy(run), 'module', index, revision)
        except ServiceError:
            return
        intent = dict(key='production-run:' + run['id'] + ':ahead:' + uuid4().hex,
                      phase='module', index=index, request=dict(expected_revision=revision),
                      active=False, request_sha256=digest(request))
        row = dict(intent=intent, index=index, predecessor_version_id=predecessor, status='queued')
        run[_SLOT] = row
        store._save(run)
    intent = row['intent']
    child = store._lookup(run, intent)
    if child is None:
        request = store._film_child_request(deepcopy(run), 'module', index, revision)
        if digest(request) != intent['request_sha256']:
            row['status'] = 'discarded'
            return
        try:
            store._require_film_configuration(run)
            store._film_service().start_module(run['owner'], run['project_id'],
                run['items'][index]['scene_id'], request, intent['key'])
        except ServiceError as error:
            # Admission is local and transactional. Resolve an ambiguous return
            # by its durable key, never submit a replacement from this path.
            if not store._lookup(run, intent):
                row.update(status='failed', error=error.code)
                return
        child = store._lookup(run, intent)
    if child is not None:
        status = child['status']
        row.update(status='ready' if status == 'completed' else
                   'running' if status in _ACTIVE else 'failed', error=child.get('error'))


def promote(store, run, index, request):
    """At normal serial admission return True only when waiting on cancellation."""
    row = run.get(_SLOT)
    if not row:
        return False
    intent = row['intent']
    previous = run['items'][index-1] if index else {}
    version = previous.get('module_version_id')
    preview = previous.get('shot_preview') or {}
    if not (_permitted(run, index) and row['index'] == index and row['status'] not in ('discarded', 'discarding')
            and version and preview.get('selected_version_id') == version == row['predecessor_version_id']
            and preview.get('status') == 'completed' and digest(request) == intent['request_sha256']):
        if discard(store, run):
            return True
    elif store._lookup(run, intent):
        # The usual _lookup + _sync chain verifies configuration, audio, module
        # package and predecessor. Failed work enters the ordinary retry path.
        run['intents']['module:' + str(index)] = intent
    del run[_SLOT]
    return False
