"""Explicit project-owned character upgrades; preserve recordings and the film clock."""
from copy import deepcopy
from .film_direction import require_character_work
import json
from uuid import uuid4

from agent_service.contracts import ServiceError, digest
from .production_layers import require

CHECKS = ('appearance', 'lighting', 'gaze', 'action_direction', 'prop_holding', 'story_state')


def lock_sha(lock):
    return lock.get('manifest_sha256', digest(lock))


def bind_calls(run, item, package, evidence):
    """Only the authenticated private host receipt may establish actual use."""
    if not package['input_document'].get('constraints', {}).get('online_characters'):
        item['character_calls'] = dict(status='not_referenced', input_sha256=package['input_sha256'],
            module_version_id=item['module_version_id'])
        return
    from .film_pose_library import enabled, validate_binding
    if evidence is None:
        require(not enabled(package['input_document']), 'film_pose_evidence_invalid', 409)
        require(not package['input_document']['constraints'].get(
            'observed_character_calls_required'), 'character_calls_changed', 409)
        item['character_calls'] = dict(status='unknown')
        return
    require(evidence.get('schema') == 'canvas-character-calls.v1'
            and evidence.get('input_sha256') == package['input_sha256']
            and evidence.get('module_sha256') == digest(package['result']['module']),
            'character_calls_changed', 409)
    if package['input_document']['constraints'].get('observed_character_calls_required'):
        import hashlib
        sources = package['input_document']['constraints']['online_characters']['sources']
        calls = evidence.get('calls')
        require(type(calls) is list and len(calls) == len(sources)
            and all(type(row) is dict and type(row.get('path')) is str for row in calls)
            and {row['path'] for row in calls} == set(sources), 'character_calls_changed', 409)
        require(all(row.get('source_sha256') == hashlib.sha256(sources[row['path']].encode()).hexdigest()
            and type(row.get('frames')) is list and bool(row['frames'])
            and all(type(frame) is int and frame >= 0 for frame in row['frames'])
            and row['frames'] == sorted(set(row['frames'])) for row in calls),
            'character_calls_changed', 409)
    if enabled(package['input_document']):
        core = package['input_document']
        validate_binding(core, evidence)
    item['character_calls'] = dict(status='verified', lock_sha256=run['art_lock_sha256'],
        module_version_id=item['module_version_id'], receipt=deepcopy(evidence), sha256=digest(evidence))


def impact(run, old_lock):
    """Unknown historical receipts are never classified as unrelated."""
    old_sha = lock_sha(old_lock)
    paths = {f"assets/art/{old_lock['series_id']}/{name}/{m['entry']}": m['files'][m['entry']]
             for name, m in old_lock['modules'].items()}
    affected, unknown = [], []
    for index, item in enumerate(run['items']):
        binding = item.get('character_calls') or {}
        if (binding.get('status') == 'not_referenced'
                and binding.get('module_version_id') == item.get('module_version_id')
                and binding.get('input_sha256') == item.get('module_input_sha256')):
            continue
        if (binding.get('status') != 'verified' or binding.get('lock_sha256') != old_sha
                or binding.get('module_version_id') != item.get('module_version_id')):
            unknown.append(index)
            continue
        receipt = binding['receipt']
        require(digest(receipt) == binding['sha256'], 'character_calls_changed', 409)
        if any(row['frames'] and paths.get(row['path']) == row['source_sha256']
               for row in receipt['calls']):
            affected.append(index)
    seams = [[i, i + 1] for i in range(len(run['items']) - 1)
             if i in affected or i + 1 in affected]
    return dict(affected_indices=affected, unknown_indices=unknown, seams=seams,
                checks=list(CHECKS))


def upgrade(runs, owner, run_id, request, idem):
    require(type(request) is dict and set(request) == {'expected_revision', 'old_candidate_id',
        'new_candidate_id', 'confirm_same_character', 'approve_reproduction'}, 'character_upgrade_invalid', 422)
    require(request['confirm_same_character'] is True and request['approve_reproduction'] is True,
            'character_upgrade_approval_required', 409)
    from .canvas_publication import published_lock
    with runs.store.lock, runs.store.transaction() as db:
        run = runs._read(db, run_id, owner)
        project = runs.store._project(db, owner, run['project_id'])
        fingerprint = digest(request)
        previous = run.get('character_upgrade') or {}
        if previous.get('request_id') == idem:
            require(previous['request_sha256'] == fingerprint, 'idempotency_conflict', 409)
            return runs.public(run, current=runs._matches(run, project, db))
        require_character_work(project)
        require(not previous, 'character_upgrade_already_opened', 409)
        runs.store._revision(project, request['expected_revision'])
        require(run.get('status') == 'completed' and runs._matches(run, project, db)
                and not run.get('cancel_requested') and not run.get('draining'),
                'character_upgrade_run_unavailable', 409)
        # Existing custody/reuse contracts cannot be silently rewritten.
        require(not any(run.get(k) for k in ('module_reuse', 'module_retries',
                'layer_manifests', 'layer_team_budget')),
                'character_upgrade_scope_unsupported', 409)
        scope = run.get('production_scope')
        require(not scope or set(scope['authorized_indices']) == set(range(len(run['items']))),
                'character_upgrade_full_scope_required', 409)
        runs._require_idle_project_children(db, run['project_id'])
        old = published_lock(db, owner, run['project_id'], request['old_candidate_id'], require_head=False)
        new = published_lock(db, owner, run['project_id'], request['new_candidate_id'])
        require(old and new and old != new and old == run.get('art_lock')
                and lock_sha(old) == run.get('art_lock_sha256'), 'character_upgrade_lock_changed', 409)
        for index, item in enumerate(run['items']):
            if not item.get('character_calls'):
                service = runs._film_service()
                creation = getattr(service, 'creation', service)
                _, package = creation._version(db, owner, item['module_version_id'])
                require(digest(package) == item['module_package_sha256'],
                        'production_run_module_package_changed', 409)
                if not package['input_document'].get('constraints', {}).get('online_characters'):
                    bind_calls(run, item, package, None)
        # Actor IDs are task-local. This explicit human mapping, scoped to this run,
        # is the authority to identify two independently published task IDs as one actor.
        report = impact(run, old)
        require(not report['unknown_indices'], 'character_upgrade_reference_evidence_required', 409)
        require(report['affected_indices'], 'character_upgrade_no_references', 409)
        history = dict(schema='canvas-character-upgrade.v1', request_id=idem,
            request_sha256=fingerprint, old_candidate_id=request['old_candidate_id'],
            new_candidate_id=request['new_candidate_id'], old_lock=old, new_lock=new,
            identity_mapping=dict(project_id=run['project_id'], run_id=run_id,
                old_character_id=old['modules']['character']['source']['character_id'],
                new_character_id=new['modules']['character']['source']['character_id'], confirmed_by=owner),
            **report, status='rebuilding', previous_items=deepcopy(run['items']),
            previous_intents=deepcopy(run['intents']),
            previous_sequence_registration=deepcopy(run.get('sequence_registration')),
            previous_sequence_lineage=deepcopy(run.get('sequence_lineage')),
            previous_draft_render_id=run.get('draft_render_id'),
            timeline_sha256=run.get('production_timeline_sha256'), film_sha256=run['film_sha256'])
        for index in report['affected_indices']:
            item = run['items'][index]
            for key in ('module_operation_id', 'module_version_id', 'module_sha256',
                        'module_input_sha256', 'module_package_sha256', 'module_engine'):
                item[key] = None
            item.update(status='queued', module_status='queued', error=None)
            item.pop('character_calls', None)
            item.pop('shot_preview', None)
            run['intents']['module:' + str(index)] = dict(phase='module', index=index,
                key='character-upgrade:' + uuid4().hex, request=None, active=False)
        run['intents']['draft'] = dict(phase='draft', index=None,
            key='character-upgrade-render:' + uuid4().hex, request=None, active=False)
        run.update(character_upgrade=history, art_lock=new, art_lock_sha256=lock_sha(new),
            character_candidate_id=request['new_candidate_id'], status='queued', phase='module',
            error=None, finished_at=None, draft_render_id=None)
        run.pop('workflow_checkpoint', None)
        registration = run.get('sequence_registration')
        if registration and registration.get('status') == 'registered':
            lineage = dict(origin_run_id=None, parent=dict(sequence_id=registration['sequence_id'],
                source=deepcopy(registration['source'])))
            run.update(sequence_lineage=lineage, sequence_lineage_sha256=digest(lineage))
        run.pop('sequence_registration', None)
        run.pop('sequence_intent', None)
        run.pop('sequence_intent_sha256', None)
        if 'workflow_approved' in run:
            run['workflow_approved'] = [stage for stage in run['workflow_approved'] if stage in ('audio','assets')]
        runs._write(db, run)
        return runs.public(run, current=True)


def review(runs, owner, run_id, request):
    require(type(request) is dict and set(request) == {'expected_revision', 'upgrade_sha256', 'scenes', 'seams'},
            'character_continuity_review_invalid', 422)
    with runs.store.lock, runs.store.transaction() as db:
        run = runs._read(db, run_id, owner)
        project = runs.store._project(db, owner, run['project_id'])
        runs.store._revision(project, request['expected_revision'])
        state = run.get('character_upgrade')
        require(state and request['upgrade_sha256'] == digest(state)
                and state['status'] == 'awaiting_review' and runs._matches(run, project, db),
                'character_continuity_review_changed', 409)
        require(run.get('production_timeline_sha256') == state['timeline_sha256']
                and run['film_sha256'] == state['film_sha256'], 'character_continuity_clock_changed', 409)
        rows = request['scenes']
        require(type(rows) is list and len(rows) == len(state['affected_indices']),
                'character_continuity_evidence_required', 409)
        for index, row in zip(state['affected_indices'], rows, strict=True):
            item = run['items'][index]
            calls = item.get('character_calls') or {}
            require(row.get('scene_id') == item['scene_id'] and calls.get('status') == 'verified'
                    and calls.get('module_version_id') == item['module_version_id']
                    and calls.get('lock_sha256') == run['art_lock_sha256']
                    and row.get('receipt_sha256') == calls.get('sha256')
                    and any(call['frames'] for call in calls['receipt']['calls']),
                    'character_continuity_evidence_required', 409)
            _checks(row.get('checks'))
            if run.get('production_scope'):
                adopted = run['production_scope'].get('adopted', {}).get(item['scene_id'])
                if adopted:
                    adopted['module_version_id'] = item['module_version_id']
        require(type(request['seams']) is list and len(request['seams']) == len(state['seams']),
                'character_continuity_seams_required', 409)
        for pair, row in zip(state['seams'], request['seams'], strict=True):
            require(row.get('indices') == pair and row.get('module_version_ids') ==
                    [run['items'][i]['module_version_id'] for i in pair], 'character_continuity_seams_changed', 409)
            _checks(row.get('checks'))
        state.update(status='reviewed', review=deepcopy(request), reviewed_by=owner)
        run['intents']['draft'] = dict(phase='draft', index=None,
            key='character-upgrade-render:' + uuid4().hex, request=None, active=False)
        run.update(status='queued', error=None, finished_at=None, blocked_reason=None)
        runs._write(db, run)
        return runs.public(run, current=True)


def _checks(value):
    require(type(value) is dict and set(value) == set(CHECKS)
            and all(type(v) is dict and set(v) == {'passed', 'observation'}
                    and v['passed'] is True and type(v['observation']) is str
                    and 0 < len(v['observation'].strip()) <= 1000 for v in value.values()),
            'character_continuity_six_checks_required', 409)


def wait_for_review(run):
    state = run.get('character_upgrade')
    if not state or state['status'] == 'reviewed':
        return False
    state['status'] = 'awaiting_review'
    run.update(status='needs_input', phase='character_continuity',
               blocked_reason='character_continuity_review_required')
    return True


def assembly_admission(run, packages, ids, timeline_sha256):
    """Server-only waiver for reviewed retained seams, never accepted from render JSON."""
    state = run['character_upgrade']
    require(state['status'] == 'reviewed' and state.get('reviewed_by') == run['owner']
            and state['timeline_sha256'] == timeline_sha256 == run.get('production_timeline_sha256')
            and state['film_sha256'] == run['film_sha256']
            and run['art_lock'] == state['new_lock']
            and run['art_lock_sha256'] == lock_sha(state['new_lock'])
            and ids == [item['module_version_id'] for item in run['items']],
            'character_continuity_review_required', 409)
    review_rows = state['review']['scenes']
    require(len(review_rows) == len(state['affected_indices']), 'character_continuity_review_changed', 409)
    for index, row in zip(state['affected_indices'], review_rows, strict=True):
        item = run['items'][index]
        require(row['scene_id'] == item['scene_id']
                and row['receipt_sha256'] == item['character_calls']['sha256']
                and item['character_calls']['module_version_id'] == item['module_version_id'],
                'character_continuity_review_changed', 409)
        _checks(row['checks'])
    require(len(state['review']['seams']) == len(state['seams']), 'character_continuity_review_changed', 409)
    for pair, row in zip(state['seams'], state['review']['seams'], strict=True):
        require(row['indices'] == pair and row['module_version_ids'] ==
                [run['items'][i]['module_version_id'] for i in pair], 'character_continuity_review_changed', 409)
        _checks(row['checks'])
    affected = set(state['affected_indices'])
    retained = []
    for index, (item, package) in enumerate(zip(run['items'], packages, strict=True)):
        require(item['module_package_sha256'] == digest(package), 'character_continuity_package_changed', 409)
        if index in affected:
            calls = item['character_calls']
            require(calls['sha256'] == digest(calls['receipt'])
                    and calls['receipt']['module_sha256'] == digest(package['result']['module'])
                    and calls['lock_sha256'] == lock_sha(state['new_lock']), 'character_calls_changed', 409)
        elif index and index - 1 in affected:
            require(item['module_version_id'] == state['previous_items'][index]['module_version_id']
                    and item['module_package_sha256'] == state['previous_items'][index]['module_package_sha256'],
                    'character_continuity_package_changed', 409)
            retained.append(index)
    return dict(run_id=run['id'], film_sha256=run['film_sha256'], timeline_sha256=timeline_sha256,
        package_sha256s=[digest(p) for p in packages], retained_seams=retained,
        review_sha256=digest(state['review']))
